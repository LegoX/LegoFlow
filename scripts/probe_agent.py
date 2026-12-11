#!/usr/bin/env python3
"""The Harbor agent that probes a student: a few calls, each one written down.

Before a small model is trusted inside a harness it has to learn from, it is asked to make a real edit through the
same proxy, with one shell tool and a finish, for a few calls. This agent runs that probe in the container Harbor
starts for the trial:

    PYTHONPATH=<repository>/scripts harbor run --path <task links> --agent-import-path probe_agent:ProbeAgent \\
        --ak probe_base_url=http://127.0.0.1:4101/v1 --ak probe_model=<served name> [--ak probe_max_calls=6] ...

Every call is one event: attempted (the request was sent), then whether it parsed and ran, and whether it changed
the source. The attempt goes on until the model calls finish or its calls are used up; the first real edit is kept
as a snapshot when it happens, and the model is left to finish the task itself, so that a solve by the model alone
is a solve. `probe_stop_at_edit` makes it stop at that first edit instead. A legal edit is a schema-valid call that ran and left a change in the repository outside the grader's
and the agent's own directories; editing a log earns none, and so does what running the code or the tests leaves
behind (`__pycache__`, a test cache, `node_modules`, a compiled file). What the student staged or committed counts as well as
what it left in the working tree, and binary files are carried in the snapshot. The first legal edit is kept as a
snapshot (`agent/snapshot/call-<k>.patch`, the whole change from the commit the container started at, and
`history.json`, the public conversation up to there), and the attempt stops there: it is the state a teacher can
continue from, and Harbor's verifier then scores the tree as it scores any trial. Without an edit the probe stops
after its last call. The trial writes `agent/probe.json`. Nothing the grader says reaches the public history,
since the probe ends before the grader runs; nor does the model's own reasoning. Commands run where the image's
working directory is, as the harness the model is later used in runs them, and every request carries the route of
the trial's own trajectory log, so that the proxy writes each trial's requests under that trial.

Of several calls in one reply only the first is run, and only it is kept in the history. A model's answer is
waited for off the event loop, so the other trials of the job go on meanwhile. `probe_api_key_env` names the
environment variable that holds the key; the key itself is never an argument.
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import json
import logging
import os
import re
import shlex
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from harbor.agents.base import BaseAgent
except ImportError:                                  # a host that only tests the probe has no Harbor
    BaseAgent = object                                # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)
TOOLS = [
    {"type": "function", "function": {"name": "shell", "description": "Run one shell command in the repository and show its output.",
                                       "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                                                      "required": ["command"]}}},
    {"type": "function", "function": {"name": "finish", "description": "End the attempt.",
                                       "parameters": {"type": "object", "properties": {}, "required": []}}},
]
FOUR_TOOLS = [
    {"type": "function", "function": {
        "name": "view_file",
        "description": "Read numbered UTF-8 lines from a source file (up to 400 lines / 12,000 chars per call).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the working directory or inside the repository."},
                "start_line": {"type": "integer", "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-indexed inclusive end line (default start_line + 249, max +399)."},
            },
            "required": ["path"],
        },
    }},
    {"type": "function", "function": {
        "name": "str_replace",
        "description": "Replace one exact unique substring in a UTF-8 file and show a unified diff.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target source file path."},
                "old_str": {"type": "string", "description": "Exact unique existing substring to replace."},
                "new_str": {"type": "string", "description": "Replacement text."},
            },
            "required": ["path", "old_str", "new_str"],
        },
    }},
    {"type": "function", "function": {
        "name": "shell",
        "description": "Run one shell command in the repository and show its output.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_sec": {"type": "integer", "description": "Optional timeout in seconds (clamped to [5, 300])."},
            },
            "required": ["command"],
        },
    }},
    {"type": "function", "function": {"name": "finish", "description": "End the attempt.",
                                       "parameters": {"type": "object", "properties": {}, "required": []}}},
]
SYSTEM = "You are fixing one issue in a repository. Use the shell tool to read files and to edit them. When the work is done, call finish."
SYSTEM_FOUR_TOOL = (
    "You are fixing one issue in the repository at the current working directory. Use view_file to read files, "
    "str_replace for targeted edits, shell for search and tests, and finish once your fix is verified."
)
PYTHON_CANDIDATES = (
    "python3",
    "python",
    "/usr/bin/python3",
    "/usr/local/bin/python3",
    "/opt/conda/bin/python",
    "/opt/venv/bin/python",
)
OUTPUT_CAP = 8000                                    # characters kept of one observation under `head` mode
HEAD_TAIL_CAP = 12000                                # characters kept under `head_tail` mode (6000 head + 6000 tail)
VIEW_MAX_LINES = 400
VIEW_DEFAULT_LINES = 250
VIEW_MAX_CHARS = 12000
DEFAULT_MAX_TOKENS = 4096                            # output budget per reply (fits multi-line edit heredocs)
NOT_SOURCE = ("/logs/", "/tests/", "/solution/", "/tmp/", ".git/")   # the grader's and the agent's own places
LEAVINGS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}     # what running code leaves behind
THINKING = re.compile(r"<think>.*?(</think>|$)", re.DOTALL)
TOOL_MARKUP_RE = re.compile(r"<tool_call>.*|</?function[^>]*>.*|</?parameter[^>]*>.*", re.DOTALL)
TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})


def tools_for(tool_set: str) -> tuple[list[dict], str]:
    """Return `(tool_schemas, system_prompt)` for `two_tool` or `four_tool`."""
    if tool_set == "two_tool":
        return TOOLS, SYSTEM
    if tool_set == "four_tool":
        return FOUR_TOOLS, SYSTEM_FOUR_TOOL
    raise ValueError(f"unsupported probe_tool_set {tool_set!r}; want 'two_tool' or 'four_tool'")


def _b64(value: str) -> str:
    """Encode one string as ASCII base64 for shell argv transport."""
    return base64.b64encode(str(value).encode("utf-8")).decode("ascii")


_PERL_RESOLVE_FILE = (
    "use Cwd qw(getcwd abs_path); use File::Basename qw(dirname); use MIME::Base64 qw(decode_base64); "
    'binmode STDOUT, ":raw"; '
    "sub _abspath { my ($p)=@_; my @o; for my $s (split m{/+}, $p) { next if $s eq '' || $s eq '.'; if ($s eq '..') { pop @o; next; } push @o, $s; } return '/' . join('/', @o); } "
    "sub _realpath { my ($p)=@_; $p=_abspath($p); my @t; while ($p ne '/' && !-e $p && !-l $p) { my ($d,$b)=($p=~m{^(.*)/([^/]+)$}); unshift @t, $b; $p=($d eq '')?'/':$d; } my $r=eval{abs_path($p)}; $r=$p if !defined $r; $r=~s{/$}{} if $r ne '/'; return @t ? ($r eq '/' ? '' : $r).'/'.join('/',@t) : $r; } "
    "my $cwd=getcwd(); "
    "my $root=_realpath($root_arg ne '' ? $root_arg : $cwd); "
    "my $parent=_realpath(dirname($root)); "
    "my $cand=($raw=~m{^/}) ? $raw : \"$cwd/$raw\"; "
    "my $real=_realpath($cand); my $abs_c=_abspath($cand); "
    "my $in_repo=($real eq $root || $root eq '/' || index($real, \"$root/\")==0); "
    "my @rel_parts=$in_repo ? split(m{/}, ($real eq $root ? '.' : ($root eq '/' ? substr($real,1) : substr($real,length($root)+1)))) : (); "
    "my @sib=map { _realpath(($parent eq '/' ? '' : $parent).\"/$_\") } qw(tests solution logs tmp); "
    "my $blk=(grep { $_ eq '.git' } @rel_parts) ? 1 : 0; "
    "if (!$blk) { for my $x (qw(tests solution logs)) { if ($abs_c eq \"/$x\" || index($abs_c, \"/$x/\")==0) { $blk=1; last; } } } "
    "if (!$blk && !$in_repo) { for my $sp (@sib) { if ($real eq $sp || index($real, \"$sp/\")==0) { $blk=1; last; } } } "
    "if ($blk) { print \"error: path not permitted: $raw\\n\"; exit 2; } "
    "if (-d $real || !-f $real) { print \"error: file not found: $raw\\n\"; exit 2; } "
)


def _python_or_perl(py_runner: str, py_args: list[str], pl_runner: str, pl_args: list[str]) -> str:
    """Wrap Python runner with multi-path Python 3 lookup and core-Perl fallback."""
    py_arg_str = " ".join(shlex.quote(a) for a in py_args)
    pl_arg_str = " ".join(shlex.quote(a) for a in pl_args)
    cands = " ".join(shlex.quote(c) for c in PYTHON_CANDIDATES)
    return (
        'PY=""; '
        'if [ "${LEGOFLOW_DISABLE_PYTHON:-0}" != "1" ]; then '
        f'for c in {cands}; do '
        'if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys; sys.exit(0 if sys.version_info[0]>=3 else 1)" >/dev/null 2>&1; '
        'then PY="$c"; break; fi; done; '
        "fi; "
        'if [ -n "$PY" ]; then '
        f'exec "$PY" -c {shlex.quote(py_runner)} {py_arg_str}; '
        "else "
        f"exec perl -e {shlex.quote(pl_runner)} {pl_arg_str}; "
        "fi"
    )


def view_file_command(path: str, start_line: int = 1, end_line: int | None = None, root: str = "") -> str:
    """Build a deterministic self-contained container command executing `view_file`."""
    payload = _b64(json.dumps({
        "path": str(path),
        "start_line": int(start_line) if start_line is not None else 1,
        "end_line": int(end_line) if end_line is not None else None,
        "root": str(root or ""),
    }))
    runner = (
        "import base64,json,os,sys;"
        "p=json.loads(base64.b64decode(sys.argv[1]).decode());"
        "raw=p['path'];root=os.path.realpath(p['root'] or os.getcwd());parent=os.path.realpath(os.path.dirname(root));"
        "cand=raw if os.path.isabs(raw) else os.path.join(os.getcwd(),raw);"
        "real=os.path.realpath(cand);"
        "abs_c=os.path.abspath(cand);"
        "in_repo=(real==root or real.startswith(root+os.sep));"
        "rel_parts=(os.path.relpath(real,root).split(os.sep) if in_repo else []);"
        "sib=[os.path.realpath(os.path.join(parent,d)) for d in ('tests','solution','logs','tmp')];"
        "blk=('.git' in rel_parts or any(abs_c==('/'+x) or abs_c.startswith('/'+x+'/') for x in ('tests','solution','logs')) "
        "or (not in_repo and any(real==x or real.startswith(x+os.sep) for x in sib)));"
        "blk and (print(f'error: path not permitted: {raw}'),sys.exit(2));"
        "(not os.path.isfile(real)) and (print(f'error: file not found: {raw}'),sys.exit(2));"
        "data=open(real,'rb').read();"
        "(b'\\x00' in data[:8192]) and (print(f'error: cannot view binary file: {raw}'),sys.exit(2));"
        "lines=data.decode('utf-8',errors='replace').splitlines();"
        "tot=len(lines);"
        "s=max(1,int(p['start_line'] or 1));"
        "e=int(p['end_line']) if p['end_line'] is not None else (s+249);"
        "e=min(tot,max(s,e),s+399);"
        "out=[];ch=0;shown_e=s-1;"
        "\nfor i in range(s,e+1):\n"
        " line=f'{i}: {lines[i-1]}'\n"
        " if out and ch+len(line)+1>12000: break\n"
        " if not out and len(line)>12000: line=line[:12000]\n"
        " out.append(line);ch+=len(line)+1;shown_e=i\n"
        "if tot==0:\n"
        " print(f'[empty file: {raw}]')\n"
        "else:\n"
        " hdr=f'[showing lines {s}-{shown_e} of {tot} in {raw}]' if s<=tot else f'[start_line {s} beyond EOF ({tot} lines) in {raw}]'\n"
        " print('\\n'.join(out+[hdr]) if out else hdr)"
    )
    pl_runner = (
        "my $raw=$ARGV[0]; my $s_arg=$ARGV[1]; my $e_arg=$ARGV[2]; my $root_arg=$ARGV[3]; "
        "use MIME::Base64 qw(decode_base64); $raw=decode_base64($raw); $root_arg=decode_base64($root_arg); "
        + _PERL_RESOLVE_FILE
        + "open my $fh,'<:raw',$real or do { print \"error: file not found: $raw\\n\"; exit 2; }; local $/; my $data=<$fh>; close $fh; $data='' if !defined $data; "
        "if (index(substr($data,0,8192),\"\\x00\")>=0) { print \"error: cannot view binary file: $raw\\n\"; exit 2; } "
        "my $has_enc=eval { require Encode; 1 }; my $text; "
        "if ($has_enc) { $text=Encode::decode('UTF-8',$data,Encode::FB_DEFAULT()); } "
        "else { my $c=$data; if (utf8::decode($c)) { $text=$c; } else { $text=''; my $i=0; my $n=length($data); while ($i<$n) { my $r=substr($data,$i); if ($r=~/\\A((?:[\\x00-\\x7F]|[\\xC2-\\xDF][\\x80-\\xBF]|\\xE0[\\xA0-\\xBF][\\x80-\\xBF]|[\\xE1-\\xEC\\xEE\\xEF][\\x80-\\xBF]{2}|\\xED[\\x80-\\x9F][\\x80-\\xBF]|\\xF0[\\x90-\\xBF][\\x80-\\xBF]{2}|[\\xF1-\\xF3][\\x80-\\xBF]{3}|\\xF4[\\x80-\\x8F][\\x80-\\xBF]{2})+)/s) { my $k=$1; $i+=length($k); utf8::decode($k); $text.=$k; } else { $text.=\"\\x{FFFD}\"; $i+=1; } } } } "
        "my @lines; pos($text)=0; while (pos($text)<length($text)) { last unless $text=~/\\G([^\\r\\n]*)(?:\\r\\n|\\r|\\n|\\z)/g; push @lines, $1; } "
        "my $tot=scalar(@lines); "
        "my $s=int($s_arg || 1); $s=1 if $s<1; "
        "my $e=($e_arg ne '') ? int($e_arg) : ($s+249); "
        "my $max_e=($e>$s)?$e:$s; $max_e=$s+399 if $max_e>$s+399; $e=($tot<$max_e)?$tot:$max_e; "
        "my @out; my ($ch,$shown_e)=(0,$s-1); "
        "for my $i ($s..$e) { my $ln=\"$i: \".$lines[$i-1]; last if @out && $ch+length($ln)+1>12000; $ln=substr($ln,0,12000) if !@out && length($ln)>12000; push @out,$ln; $ch+=length($ln)+1; $shown_e=$i; } "
        "my $raw_u=$raw; utf8::decode($raw_u); "
        "my $msg; if ($tot==0) { $msg=\"[empty file: $raw_u]\"; } else { my $hdr=($s<=$tot)?\"[showing lines $s-$shown_e of $tot in $raw_u]\":\"[start_line $s beyond EOF ($tot lines) in $raw_u]\"; $msg=@out ? join(\"\\n\",@out,$hdr) : $hdr; } "
        "if ($has_enc) { $msg=Encode::encode('UTF-8',$msg); } else { utf8::encode($msg); } "
        "print \"$msg\\n\";"
    )
    pl_args = [
        _b64(path),
        str(int(start_line) if start_line is not None else 1),
        "" if end_line is None else str(int(end_line)),
        _b64(root or ""),
    ]
    return _python_or_perl(runner, [payload], pl_runner, pl_args)


def str_replace_command(path: str, old_str: str, new_str: str, root: str = "") -> str:
    """Build a deterministic self-contained container command executing unique `str_replace`."""
    payload = _b64(json.dumps({
        "path": str(path),
        "old_str": str(old_str),
        "new_str": str(new_str),
        "root": str(root or ""),
    }))
    runner = (
        "import base64,difflib,json,os,sys,tempfile;"
        "p=json.loads(base64.b64decode(sys.argv[1]).decode());"
        "raw=p['path'];old=p['old_str'];new=p['new_str'];root=os.path.realpath(p['root'] or os.getcwd());parent=os.path.realpath(os.path.dirname(root));"
        "cand=raw if os.path.isabs(raw) else os.path.join(os.getcwd(),raw);"
        "real=os.path.realpath(cand);abs_c=os.path.abspath(cand);"
        "in_repo=(real==root or real.startswith(root+os.sep));"
        "rel_parts=(os.path.relpath(real,root).split(os.sep) if in_repo else []);"
        "sib=[os.path.realpath(os.path.join(parent,d)) for d in ('tests','solution','logs','tmp')];"
        "blk=('.git' in rel_parts or any(abs_c==('/'+x) or abs_c.startswith('/'+x+'/') for x in ('tests','solution','logs')) "
        "or (not in_repo and any(real==x or real.startswith(x+os.sep) for x in sib)));"
        "blk and (print(f'error: path not permitted: {raw}'),sys.exit(2));"
        "(not old) and (print('error: old_str must be non-empty'),sys.exit(1));"
        "(not os.path.isfile(real)) and (print(f'error: file not found: {raw}'),sys.exit(2));"
        "raw_b=open(real,'rb').read();"
        "(b'\\x00' in raw_b[:8192]) and (print(f'error: cannot edit binary file: {raw}'),sys.exit(2));"
        "\ntry: text=raw_b.decode('utf-8')\n"
        "except UnicodeDecodeError: print(f'error: file is not valid UTF-8: {raw}');sys.exit(2)\n"
        "cnt=text.count(old)\n"
        "if cnt==0: print(f'error: old_str not found in {raw}');sys.exit(1)\n"
        "if cnt>1: print(f'error: old_str matched {cnt} times in {raw}; provide more context');sys.exit(1)\n"
        "upd=text.replace(old,new,1)\n"
        "st=os.stat(real);fd,tmp=tempfile.mkstemp(dir=os.path.dirname(real),prefix='.legoflow_edit_')\n"
        "try:\n"
        " with os.fdopen(fd,'wb') as fh: fh.write(upd.encode('utf-8'))\n"
        " os.chmod(tmp,st.st_mode);os.replace(tmp,real)\n"
        "except BaseException:\n"
        " os.path.exists(tmp) and os.unlink(tmp);raise\n"
        "diff=''.join(difflib.unified_diff(text.splitlines(True),upd.splitlines(True),fromfile='a/'+raw,tofile='b/'+raw,n=3))\n"
        "print(diff.rstrip() or f'updated {raw}')"
    )
    pl_runner = (
        "use MIME::Base64 qw(decode_base64); "
        "my $raw=decode_base64($ARGV[0]); my $old_b=decode_base64($ARGV[1]); my $new_b=decode_base64($ARGV[2]); my $root_arg=decode_base64($ARGV[3]); "
        + _PERL_RESOLVE_FILE
        + "if ($old_b eq '') { print \"error: old_str must be non-empty\\n\"; exit 1; } "
        "open my $fh,'<:raw',$real or do { print \"error: file not found: $raw\\n\"; exit 2; }; local $/; my $raw_b=<$fh>; close $fh; $raw_b='' if !defined $raw_b; "
        "if (index(substr($raw_b,0,8192),\"\\x00\")>=0) { print \"error: cannot edit binary file: $raw\\n\"; exit 2; } "
        "my $has_enc=eval { require Encode; 1 }; my ($text,$old,$new); "
        "if ($has_enc) { $text=eval { Encode::decode('UTF-8',$raw_b,Encode::FB_CROAK()|Encode::LEAVE_SRC()) }; if ($@) { print \"error: file is not valid UTF-8: $raw\\n\"; exit 2; } $old=eval { Encode::decode('UTF-8',$old_b,Encode::FB_CROAK()|Encode::LEAVE_SRC()) }; $new=eval { Encode::decode('UTF-8',$new_b,Encode::FB_CROAK()|Encode::LEAVE_SRC()) }; } "
        "else { $text=$raw_b; if (!utf8::decode($text)) { print \"error: file is not valid UTF-8: $raw\\n\"; exit 2; } $old=$old_b; utf8::decode($old); $new=$new_b; utf8::decode($new); } "
        "my ($cnt,$pos,$first_idx,$olen)=(0,0,-1,length($old)); "
        "while ((my $idx=index($text,$old,$pos))>=0) { $first_idx=$idx if $cnt==0; $cnt++; $pos=$idx+$olen; } "
        "if ($cnt==0) { print \"error: old_str not found in $raw\\n\"; exit 1; } "
        "if ($cnt>1) { print \"error: old_str matched $cnt times in $raw; provide more context\\n\"; exit 1; } "
        "my $upd=substr($text,0,$first_idx).$new.substr($text,$first_idx+$olen); "
        "my $upd_b=$upd; if ($has_enc) { $upd_b=Encode::encode('UTF-8',$upd); } else { utf8::encode($upd_b); } "
        "my @st=stat($real); my $mode=@st ? ($st[2]&07777) : 0644; my $dir=dirname($real); "
        "my ($tmp,$orig_tmp); "
        "END { unlink $tmp if defined $tmp && -e $tmp; unlink $orig_tmp if defined $orig_tmp && -e $orig_tmp; } "
        "for (0..9) { my $c=\"$dir/.legoflow_edit_$$.\".int(rand(1000000000)); if (!-e $c && open(my $tfh,'>:raw',$c)) { binmode $tfh,':raw'; print $tfh $upd_b; close $tfh; $tmp=$c; last; } } "
        "die \"error: failed to write temp file\\n\" if !defined $tmp; "
        "if ($raw_b ne $upd_b) { for (0..9) { my $c=\"$dir/.legoflow_orig_$$.\".int(rand(1000000000)); if (!-e $c && open(my $ofh,'>:raw',$c)) { binmode $ofh,':raw'; print $ofh $raw_b; close $ofh; $orig_tmp=$c; last; } } } "
        "chmod $mode, $tmp; rename $tmp, $real or die \"error: failed to replace file: $!\\n\"; $tmp=undef; "
        "my $diff=''; "
        "if (defined $orig_tmp) { if (open my $dfh,'-|','diff','-u','--label',\"a/$raw\",'--label',\"b/$raw\",$orig_tmp,$real) { local $/; $diff=<$dfh>; close $dfh; $diff='' if !defined $diff; } } "
        "$diff=~s/\\s+\\z//; print(($diff ne '' ? $diff : \"updated $raw\").\"\\n\");"
    )
    pl_args = [_b64(path), _b64(old_str), _b64(new_str), _b64(root or "")]
    return _python_or_perl(runner, [payload], pl_runner, pl_args)


def is_source(name: str) -> bool:
    """Whether a changed path is the repository's own source: outside the grader's and the agent's own places, and
    not what running the code or the tests leaves behind anywhere in the tree. A test run that only writes its
    cache is no edit."""
    return not name.startswith(NOT_SOURCE) and not LEAVINGS.intersection(f"/{name}/".split("/")) \
        and not name.endswith((".pyc", ".pyo"))


def bounded(text: str, *, mode: str = "head", cap: int | None = None) -> str:
    """An observation as the model sees it: head-only (`head`, 8k) or head+tail (`head_tail`, 12k)."""
    text = (text or "").strip()
    if not text:
        return "(no output)"
    if mode == "head_tail":
        limit = int(cap or HEAD_TAIL_CAP)
        if len(text) <= limit:
            return text
        half = limit // 2
        return f"{text[:half]}\n...[truncated {len(text) - (2 * half)} chars]...\n{text[-half:]}"
    if mode != "head":
        raise ValueError(f"unsupported probe_clip_mode {mode!r}; want 'head' or 'head_tail'")
    limit = int(cap or OUTPUT_CAP)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n... (the rest of the output was cut)"


def _post(base_url: str, body: dict, key: str | None, route: str = "") -> dict:
    """One request to the model, blocking: it runs in a thread of its own."""
    request = urllib.request.Request(f"{base_url.rstrip('/')}/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {key}"} if key else {}),
                                              **({"x-trajectory-output-path": route} if route else {})})
    with urllib.request.urlopen(request, timeout=600) as response:
        return json.loads(response.read())


def trajectory_route(logs_dir: Path) -> str:
    """Where the proxy's logger writes this trial's requests: its job and its trial, as the scaffold agents route
    theirs. Without the route every request of a job lands in one shared file."""
    try:
        from harbor.agents.custom.trajectory_routing import trajectory_output_route
        return trajectory_output_route(Path(logs_dir), "litellm-trajectory.jsonl")
    except ImportError:                                  # a host that only tests the probe has no Harbor
        resolved = Path(logs_dir).resolve()
        return f"{resolved.parent.parent.name}/{resolved.parent.name}" if resolved.name == "agent" else ""


def http_transport(base_url: str, model: str, key: str | None, thinking: bool, route: str = "",
                   max_tokens: int = DEFAULT_MAX_TOKENS, *, temperature: float = 0.0, top_p: float = 1.0,
                   reasoning_effort: str | None = None, extra_body: dict | None = None,
                   http_retries: int = 4, retry_backoff_sec: float = 0.5):
    """The model behind an OpenAI-compatible endpoint, as the block's proxy serves it, with transient HTTP retries."""
    async def transport(messages: list[dict], tools: list[dict]) -> dict:
        body: dict = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
            **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}),
        }
        if float(top_p) != 1.0:
            body["top_p"] = float(top_p)
        if reasoning_effort:
            body["reasoning_effort"] = str(reasoning_effort)
        if isinstance(extra_body, dict) and extra_body:
            body.update(extra_body)
        attempts = max(1, int(http_retries) + 1)
        last_failure: Exception | None = None
        for attempt in range(attempts):
            try:
                reply = await asyncio.to_thread(_post, base_url, body, key, route)   # never on the loop the other trials run on
                message = reply["choices"][0]["message"]
                return message | {"_usage": reply.get("usage")}
            except urllib.error.HTTPError as failure:
                if failure.code not in TRANSIENT_HTTP_CODES:
                    raise ConnectionError(f"the endpoint answered nothing usable: {failure}") from failure
                last_failure = failure
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError,
                    KeyError, IndexError, TypeError, ValueError) as failure:
                last_failure = failure
            if attempt + 1 < attempts and retry_backoff_sec > 0:
                await asyncio.sleep(float(retry_backoff_sec) * (2 ** attempt))
        raise ConnectionError(f"the endpoint answered nothing usable: {last_failure}") from last_failure

    return transport


def parse_call(message: dict) -> tuple[str | None, dict | None, str | None]:
    """The first tool the model called and its arguments, or why the call cannot be run."""
    calls = [call for call in message.get("tool_calls") or [] if isinstance(call, dict)]
    if not calls:
        return None, None, "the model called no tool"
    function = calls[0].get("function") if isinstance(calls[0].get("function"), dict) else {}
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (ValueError, TypeError):
        return None, None, f"the call's arguments are not JSON: {str(function.get('arguments'))[:120]!r}"
    if not isinstance(arguments, dict):
        return None, None, "the call's arguments are not an object"
    return str(function.get("name") or ""), arguments, None


def said(message: dict) -> str | None:
    """What the model said out loud, its reasoning left out."""
    return THINKING.sub("", str(message.get("content") or "")).strip() or None


def _clip_thought(text: str, max_chars: int, *, from_end: bool = False) -> str | None:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return None
    if len(text) <= max_chars:
        return text
    if not from_end:
        prefix = text[:max_chars]
        for sep in ("\n", ". ", "! ", "? "):
            cut = prefix.rfind(sep)
            if cut >= max_chars // 2:
                return prefix[:cut + (1 if sep != "\n" else 0)].rstrip()
        cut = prefix.rfind(" ")
        return (prefix[:cut] if cut > max_chars // 2 else prefix).rstrip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    kept: list[str] = []
    for sent in reversed(sentences):
        candidate = f"{sent} {' '.join(kept)}".strip() if kept else sent
        if len(candidate) <= max_chars:
            kept.append(sent)
        elif not kept:
            tail = sent[-max_chars:]
            cut = tail.find(" ")
            return (tail[cut + 1:] if 0 < cut < len(tail) // 2 else tail).strip() or None
        else:
            break
    return " ".join(reversed(kept)).strip() or None


def concise_thought(message: dict, max_chars: int = 400) -> str | None:
    """Bounded visible action-planning thought from a model message (`content` else concluding `reasoning_content`)."""
    content_raw = TOOL_MARKUP_RE.sub("", THINKING.sub("", str(message.get("content") or ""))).strip()
    if content_raw:
        return _clip_thought(content_raw, max_chars, from_end=False)
    reasoning_raw = TOOL_MARKUP_RE.sub("", THINKING.sub("", str(message.get("reasoning_content") or ""))).strip()
    if not reasoning_raw:
        return None
    paras = [p.strip() for p in re.split(r"\n\s*\n", reasoning_raw) if p.strip()]
    if not paras:
        return None
    return _clip_thought(paras[-1], max_chars, from_end=True)


def trajectory_thoughts(trial: Path) -> list[tuple[str, str, str | None]]:
    """Extract `(tool_name, command_or_empty, concise_thought)` per valid tool call in `litellm-trajectory.jsonl`."""
    traj = trial / "agent" / "litellm-trajectory.jsonl"
    if not traj.is_file():
        return []
    found: list[tuple[str, str, str | None]] = []
    for raw in traj.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        rb = row.get("response_body") or row.get("response") or {}
        if not isinstance(rb, dict):
            continue
        choices = rb.get("choices") or []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
        if not isinstance(msg, dict):
            continue
        tool, arguments, problem = parse_call(msg)
        if problem:
            continue
        thought = concise_thought(msg)
        if tool == "finish":
            found.append(("finish", "", thought))
        elif tool == "shell":
            cmd = str((arguments or {}).get("command") or "").strip()
            if cmd:
                found.append(("shell", cmd, thought))
        elif tool in ("view_file", "str_replace"):
            found.append((tool, json.dumps(arguments or {}, sort_keys=True), thought))
    return found


def counted(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


async def git(environment, root: str, *parts: str) -> tuple[int, str, str]:
    """A git command in the repository with names printed as they are: its status, output and errors."""
    shown = await environment.exec(command=f"git -C {shlex.quote(root)} -c core.quotePath=false "
                                           f"{' '.join(shlex.quote(part) for part in parts)}", user="root")
    return shown.return_code, shown.stdout or "", shown.stderr or ""


def names(text: str) -> list[str]:
    """The names in a `git -z` listing."""
    return [name for name in text.split("\0") if name]


async def untracked(environment, root: str) -> list[str]:
    """The files git does not track and does not ignore, as the tree stands."""
    return names((await git(environment, root, "ls-files", "--others", "--exclude-standard", "-z"))[1])


async def source_state(environment, root: str, base: str = "HEAD", present: list[str] | None = None) -> dict:
    """The repository's change from `base`, the commit its tree started at, as one patch `git apply` takes on a
    tree at `base`: what was staged, left in the working tree or committed since, binary files included, and new
    files against nothing. `files` names what changed, whatever the characters in a name. Files the image left
    untracked when the tree started (`present`) are the image's, not the actor's. `overwritten` names the changed
    files that were tracked at `base`: an edit of a file that was there, as against a file made anew; an untracked
    file the image shipped that was changed is in neither list. shortcut: an edit to one of those is not seen, since
    git keeps nothing to compare it with."""
    code, patch, _ = await git(environment, root, "diff", "--binary", base)
    patch = patch if code == 0 else ""
    _, changed, _ = await git(environment, root, "diff", "--name-only", "-z", base)
    files = names(changed)
    for name in await untracked(environment, root):
        if name in (present or ()) or not is_source(name):
            continue
        patch += (await git(environment, root, "diff", "--no-index", "--binary", "--", "/dev/null", name))[1]
        files.append(name)
    files = [name for name in files if is_source(name)]
    _, status, _ = await git(environment, root, "diff", "--name-only", "-z", "--diff-filter=MDRT", base)
    overwritten = [name for name in names(status) if is_source(name)]   # files that were there before and changed
    return {"patch": patch, "files": files, "changed": bool(files), "overwritten": overwritten}


class ProbeAgent(BaseAgent):                          # type: ignore[misc,valid-type]
    """Harbor agent that probes a student with a few calls, each one written down. `probe_actor` names who is at
    work: the same harness puts a teacher to work (`teacher`), so that what the teacher does is already in the
    student's tools."""

    _command_timeout = 600                          # seconds one shell command may take
    _stop_at_edit = False                           # whether the attempt stops at the first real edit
    _tool_set = "two_tool"
    _tools = TOOLS
    _system_prompt = SYSTEM
    _clip_mode = "head"

    @staticmethod
    def name() -> str:
        return "probe"

    def version(self) -> str:
        return "1.0.0"

    def __init__(self, logs_dir: Path, model_name: str | None = None, probe_base_url: str | None = None,
                 probe_model: str | None = None, probe_api_key_env: str = "LF_LLM_API_KEY", probe_max_calls: int = 6,
                 probe_thinking: bool = False, probe_stop_at_edit: int = 0, probe_actor: str = "student",
                 probe_max_tokens: int = DEFAULT_MAX_TOKENS, probe_tool_set: str = "two_tool",
                 probe_clip_mode: str = "head", probe_temperature: float = 0.0, probe_top_p: float = 1.0,
                 probe_reasoning_effort: str | None = None, probe_extra_body: dict | str | None = None,
                 probe_http_retries: int = 4, probe_transport=None, **kwargs):
        if BaseAgent is object:
            self.logs_dir, self.model_name = logs_dir, model_name
        else:
            super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self._max_calls, self._stop_at_edit = int(probe_max_calls), bool(int(probe_stop_at_edit))
        self._actor, self._record_name = str(probe_actor), Path("probe.json")     # who is at work: the student, or a teacher
        self._tool_set = str(probe_tool_set or "two_tool")
        self._tools, self._system_prompt = tools_for(self._tool_set)
        if str(probe_clip_mode or "head") not in ("head", "head_tail"):
            raise ValueError(f"unsupported probe_clip_mode {probe_clip_mode!r}; want 'head' or 'head_tail'")
        self._clip_mode = str(probe_clip_mode or "head")
        extra = json.loads(probe_extra_body) if isinstance(probe_extra_body, str) and probe_extra_body.strip() else probe_extra_body
        self._transport = probe_transport or http_transport(
            probe_base_url or "", probe_model or model_name or "",
            os.environ.get(probe_api_key_env), bool(probe_thinking),
            trajectory_route(logs_dir), int(probe_max_tokens),
            temperature=float(probe_temperature), top_p=float(probe_top_p),
            reasoning_effort=probe_reasoning_effort, extra_body=extra if isinstance(extra, dict) else None,
            http_retries=int(probe_http_retries),
        )

    async def setup(self, environment) -> None:
        return None

    def _write(self, environment, name: Path, text: str) -> None:
        path = self.logs_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if getattr(environment, "is_mounted", False):
            path.touch()
        path.write_text(text, encoding="utf-8")

    def _record(self) -> dict:
        return {"task": None, "actor": self._actor, "tool_set": self._tool_set, "clip_mode": self._clip_mode,
                "max_calls": self._max_calls, "calls_left": self._max_calls, "events": [],
                "first_legal_edit": None, "snapshot": None, "snapshot_pre_edit": None, "snapshot_terminal": None,
                "solved": None, "cost": {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}, "error": None}

    def _name_task(self, record: dict) -> None:
        """The task's full name, as Harbor's configuration gives it: a trial directory's name holds only its first
        thirty-two characters."""
        try:
            config = json.loads((self.logs_dir.parent / "config.json").read_text(encoding="utf-8"))
            task = config.get("task") or {}
            record["task"] = str(task.get("name") or Path(str(task.get("path") or "")).name or None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass                                     # a trial without a readable configuration still probes

    async def _repository(self, environment) -> str:
        found = await environment.exec(command="git rev-parse --show-toplevel", user="root")
        root = (found.stdout or "").strip()
        if found.return_code != 0 or not root:
            raise RuntimeError("the container has no repository to work in")
        return root

    def _prepare_tool(self, tool: str | None, arguments: dict | None, root: str) -> tuple[str | None, int, dict | None, str | None]:
        """Resolve parsed tool call into `(container_command, timeout_sec, normalized_arguments, error_note)`."""
        args = arguments or {}
        if tool == "shell" and str(args.get("command") or "").strip():
            command = str(args["command"]).strip()
            raw_timeout = args.get("timeout_sec") if self._tool_set == "four_tool" else None
            timeout_sec = max(5, min(300, int(raw_timeout))) if raw_timeout is not None else self._command_timeout
            return command, timeout_sec, {"command": command}, None
        if self._tool_set == "four_tool" and tool == "view_file" and str(args.get("path") or "").strip():
            path = str(args["path"]).strip()
            start = max(1, int(args["start_line"])) if args.get("start_line") is not None else 1
            end = int(args["end_line"]) if args.get("end_line") is not None else None
            norm = {"path": path, **({"start_line": start} if args.get("start_line") is not None else {}),
                    **({"end_line": end} if end is not None else {})}
            return view_file_command(path, start, end, root=root), 60, norm, None
        if self._tool_set == "four_tool" and tool == "str_replace" and str(args.get("path") or "").strip() \
                and "old_str" in args and "new_str" in args:
            path, old_str, new_str = str(args["path"]).strip(), str(args.get("old_str") or ""), str(args.get("new_str") or "")
            return str_replace_command(path, old_str, new_str, root=root), 60, {"path": path, "old_str": old_str, "new_str": new_str}, None
        return None, self._command_timeout, None, "the call names no tool this probe runs, or invalid arguments"

    async def _calls(self, environment, root: str, messages: list[dict], record: dict, stop_at_edit: bool,
                     snapshot: bool, base: str = "HEAD", present: list[str] | None = None, before: str = "") -> None:
        """Up to the probe's calls through the model, each one an event in the record, from the history
        `messages`, which grows as the model goes on. Stops at a finish, at the first real edit when
        `stop_at_edit`, or when the model cannot be reached. Commands run in the container's own working
        directory; `root` is only where the repository, and so the change, is read. A call is a real edit when it
        leaves the tree different from how it found it (`before` is the tree before the first call)."""
        for call in range(1, self._max_calls + 1):
            event = {"call": call, "actor": self._actor, "attempted": True, "parsed": False, "executed": False,
                     "legal_edit": False, "tool": None, "command": None, "arguments": None, "observation": None,
                     "files": [], "seconds": 0.0, "usage": None, "note": None}
            started = time.monotonic()
            record["events"].append(event)
            record["calls_left"] = self._max_calls - len(record["events"])     # kept with the event: a crash leaves it right
            try:
                message = await self._transport(messages, self._tools)
            except Exception as failure:        # noqa: BLE001  (the model could not be reached: one attempt, nothing run)
                event["note"] = f"the model could not be reached: {type(failure).__name__}: {failure}"[:300]
                record["error"] = event["note"]
                break
            event["seconds"] = round(time.monotonic() - started, 1)
            record["cost"]["seconds"] = round(record["cost"]["seconds"] + event["seconds"], 1)
            usage = message.get("_usage") if isinstance(message.get("_usage"), dict) else {}
            event["usage"] = usage or None
            for field in ("prompt_tokens", "completion_tokens"):
                record["cost"][field] += counted(usage.get(field))
            calls = [item for item in message.get("tool_calls") or [] if isinstance(item, dict)]
            tool, arguments, problem = parse_call(message)
            observation = "error: call a tool with a JSON object as its arguments."
            state = {"patch": "", "files": [], "changed": False, "overwritten": []}
            pre_patch = before
            if problem:
                event["note"] = problem
                observation = f"error: {problem}"
            elif tool == "finish":
                event.update(parsed=True, executed=True, tool="finish", arguments={}, note="finish", thought=concise_thought(message))
                if snapshot and record.get("snapshot_terminal") is not None:
                    self._write(environment, Path("snapshot") / "terminal_history.json", json.dumps(messages, indent=1))
                break
            else:
                exec_cmd, exec_timeout, norm_args, prep_err = self._prepare_tool(tool, arguments, root)
                if prep_err is not None or exec_cmd is None:
                    event["note"] = prep_err or "the call names no tool this probe runs, or an empty command"
                    observation = f"error: {event['note']}"
                else:
                    event.update(parsed=True, tool=tool, arguments=norm_args,
                                 command=(norm_args["command"] if tool == "shell" else None),
                                 thought=concise_thought(message))
                    if len(calls) > 1:
                        event["note"] = f"only the first of {len(calls)} calls was run"
                    try:
                        shown = await environment.exec(command=exec_cmd, user="root", timeout_sec=exec_timeout)
                        event["executed"] = True
                        raw_obs = (shown.stdout or "") + (shown.stderr or "")
                        clipped = bounded(raw_obs, mode=self._clip_mode)
                        observation = clipped if (tool == "view_file" and shown.return_code == 0) else f"{clipped}\n(exit status {shown.return_code})"
                        state = await source_state(environment, root, base, present)
                        event.update(legal_edit=state["changed"] and state["patch"] != before, files=state["files"],
                                     overwrites=state["overwritten"])
                        before = state["patch"]
                    except RuntimeError as failure:     # Harbor raises when a command runs out of time: one call spent
                        event["note"] = f"the command did not finish: {failure}"
                        observation = f"error: {event['note']}"
            event["observation"] = observation
            content = said(message)
            messages.append({"role": "assistant", "content": content if calls else (content or " ")}
                            | ({"tool_calls": calls[:1]} if calls else {}))
            if calls:
                messages.append({"role": "tool", "tool_call_id": calls[0].get("id"), "content": observation})
            else:
                messages.append({"role": "user", "content": observation})
            if event["legal_edit"] and record["first_legal_edit"] is None:
                record["first_legal_edit"] = call
                if snapshot:
                    self._write(environment, Path("snapshot") / "history.json", json.dumps(messages, indent=1))
                    self._write(environment, Path("snapshot") / f"call-{call}.patch", state["patch"])
                    record["snapshot"] = {"call": call, "patch": f"call-{call}.patch"}
                    self._write(environment, Path("snapshot") / "pre_edit_history.json", json.dumps(messages[:-2], indent=1))
                    self._write(environment, Path("snapshot") / "pre_edit.patch", pre_patch)
                    record["snapshot_pre_edit"] = {"call": call - 1, "edit_call": call, "history": "pre_edit_history.json",
                                                   "patch": "pre_edit.patch"}
                if stop_at_edit:
                    if snapshot:
                        self._write(environment, Path("snapshot") / "terminal_history.json", json.dumps(messages, indent=1))
                        self._write(environment, Path("snapshot") / "terminal.patch", state["patch"])
                        record["snapshot_terminal"] = {"call": call, "files": list(state["files"]),
                                                       "patch": "terminal.patch", "history": "terminal_history.json"}
                    break                            # the first real edit is where a teacher would continue
            if snapshot and state["changed"]:
                self._write(environment, Path("snapshot") / "terminal_history.json", json.dumps(messages, indent=1))
                self._write(environment, Path("snapshot") / "terminal.patch", state["patch"])
                record["snapshot_terminal"] = {"call": call, "files": list(state["files"]),
                                               "patch": "terminal.patch", "history": "terminal_history.json"}
            elif snapshot and record.get("snapshot_terminal") is not None:
                self._write(environment, Path("snapshot") / "terminal_history.json", json.dumps(messages, indent=1))
                record["snapshot_terminal"]["call"] = call

    async def run(self, instruction: str, environment, context) -> None:
        """Probe the task and write the record, whatever went wrong."""
        record = self._record()
        try:
            self._name_task(record)
            root = await self._repository(environment)
            base = (await git(environment, root, "rev-parse", "HEAD"))[1].strip() or "HEAD"   # where the tree started
            record["base_commit"] = base
            present = await untracked(environment, root)              # what the image itself left, never the actor's
            started = (await source_state(environment, root, base, present))["patch"]   # the tree as the model finds it
            messages: list[dict] = [{"role": "system", "content": self._system_prompt}, {"role": "user", "content": instruction}]
            record["workdir"] = (await environment.exec(command="pwd", user="root")).stdout.strip()   # where its commands start
            await self._calls(environment, root, messages, record, stop_at_edit=self._stop_at_edit, snapshot=True, base=base,
                              present=present, before=started)
        except asyncio.CancelledError:
            record["error"] = "CancelledError: trial timed out"
            raise
        except Exception as failure:                  # the record is written in either case
            logger.warning("the probe of task %s could not run: %s: %s", record["task"], type(failure).__name__, failure, exc_info=True)
            record["error"] = f"{type(failure).__name__}: {failure}"
        finally:
            try:
                self._write(environment, self._record_name, json.dumps(record, indent=1))
            except OSError as failure:
                logger.error("the record of task %s could not be written: %s", record["task"], failure)

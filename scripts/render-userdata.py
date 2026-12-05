#!/usr/bin/env python3
"""Render the LaunchTemplate UserData the way CloudFormation does and measure it.

EC2 refuses user data over 16384 bytes (raw, before base64) with
"InvalidUserData.Malformed". cfn-lint and validate-template do not check this, and
the limit applies AFTER Fn::Sub expansion, so the template file size says little.

  scripts/render-userdata.py [--template infra/kirocrew.yaml] [--params FILE]
                             [--stack NAME] [--limit 15000] [--blocks] [--dump FILE]

Exit 0 when the rendered size is <= --limit, 1 when it is over, 2 on a render error.
Values: parameter defaults from the template, overridden by --params (a CloudFormation
parameters JSON list; UsePreviousValue entries are skipped). Any resource Ref or
GetAtt gets a 64-character stand-in, longer than a real id, so the number errs high.
Needs PyYAML only.
"""
import argparse
import json
import re
import sys

import yaml

PLACEHOLDER = "x" * 64  # resource ids and ARNs are shorter than this


class Loader(yaml.SafeLoader):
    pass


def _tag(name):
    key = name if name in ("Ref", "Condition") else "Fn::" + name

    def ctor(loader, node):
        if isinstance(node, yaml.ScalarNode):
            val = loader.construct_scalar(node)
            if name == "GetAtt":
                val = val.split(".", 1)
        elif isinstance(node, yaml.SequenceNode):
            val = loader.construct_sequence(node, deep=True)
        else:
            val = loader.construct_mapping(node, deep=True)
        return {key: val}

    return ctor


for _n in ("Ref", "Sub", "GetAtt", "If", "Join", "Select", "Split", "Equals", "Not",
           "And", "Or", "Base64", "FindInMap", "ImportValue", "Condition", "GetAZs",
           "Cidr", "Transform", "Contains"):
    Loader.add_constructor("!" + _n, _tag(_n))


class Ctx:
    def __init__(self, tpl, params, stack):
        self.tpl = tpl
        self.stack = stack
        self.params = {}
        for k, v in (tpl.get("Parameters") or {}).items():
            if "Default" in v:
                self.params[k] = str(v["Default"])
        self.params.update(params)
        self.pseudo = {"AWS::StackName": stack, "AWS::Region": "us-east-1",
                       "AWS::AccountId": "915948455260", "AWS::Partition": "aws",
                       "AWS::URLSuffix": "amazonaws.com"}
        self.conds = {}

    def cond(self, name):
        if name not in self.conds:
            self.conds[name] = bool(self.ev((self.tpl.get("Conditions") or {})[name]))
        return self.conds[name]

    def ref(self, name):
        if name in self.pseudo:
            return self.pseudo[name]
        if name in self.params:
            return self.params[name]
        return PLACEHOLDER

    def sub(self, s, local):
        def rep(m):
            tok = m.group(1)
            if tok.startswith("!"):
                return "${" + tok[1:] + "}"
            if tok in local:
                return str(self.ev(local[tok]))
            if "." in tok:
                return PLACEHOLDER
            return str(self.ref(tok))
        return re.sub(r"\$\{([^}]*)\}", rep, s)

    def ev(self, n):
        if isinstance(n, list):
            return [self.ev(x) for x in n]
        if not isinstance(n, dict):
            return n
        if len(n) != 1:
            return {k: self.ev(v) for k, v in n.items()}
        (k, v), = n.items()
        if k == "Ref":
            return self.ref(v)
        if k == "Condition":
            return self.cond(v)
        if k == "Fn::GetAtt":
            return PLACEHOLDER
        if k == "Fn::Sub":
            if isinstance(v, str):
                return self.sub(v, {})
            return self.sub(v[0], v[1])
        if k == "Fn::If":
            return self.ev(v[1] if self.cond(v[0]["Condition"] if isinstance(v[0], dict) else v[0]) else v[2])
        if k == "Fn::Join":
            return v[0].join(str(self.ev(x)) for x in self.ev(v[1]))
        if k == "Fn::Select":
            return self.ev(v[1])[int(self.ev(v[0]))]
        if k == "Fn::Split":
            return self.ev(v[1]).split(v[0])
        if k == "Fn::Equals":
            a, b = self.ev(v[0]), self.ev(v[1])
            return str(a) == str(b)
        if k == "Fn::Not":
            return not self.ev(v[0])
        if k == "Fn::And":
            return all(self.ev(x) for x in v)
        if k == "Fn::Or":
            return any(self.ev(x) for x in v)
        if k == "Fn::FindInMap":
            m, k1, k2 = (str(self.ev(x)) for x in v)
            return self.tpl["Mappings"][m][k1][k2]
        if k == "Fn::Base64":
            return self.ev(v)
        return {k: self.ev(v)}


def load_params(path):
    out = {}
    if not path:
        return out
    d = json.load(open(path))
    items = d if isinstance(d, list) else d.get("Parameters", [])
    for p in items:
        if "ParameterValue" in p and not p.get("UsePreviousValue"):
            out[p["ParameterKey"]] = str(p["ParameterValue"])
    return out


def find_userdata(tpl):
    for name, res in tpl["Resources"].items():
        if res.get("Type") == "AWS::EC2::LaunchTemplate":
            return name, res["Properties"]["LaunchTemplateData"]["UserData"]
    raise SystemExit("no AWS::EC2::LaunchTemplate with UserData found")


def blocks(text):
    """Heredoc bodies by target file, plus the shell outside them."""
    out, rest, lines, i = [], 0, text.split("\n"), 0
    total = len(text.encode())
    inside = 0
    while i < len(lines):
        m = re.match(r"cat\s*>\s*(\S+)\s*<<-?\s*'?(\w+)'?", lines[i])
        if m:
            tag, j, size = m.group(2), i + 1, 0
            while j < len(lines) and lines[j].strip() != tag:
                size += len(lines[j].encode()) + 1
                j += 1
            out.append((m.group(1), size))
            inside += size
            i = j
        i += 1
    out.sort(key=lambda x: -x[1])
    out.append(("(shell outside heredocs, incl. headers)", total - inside))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", default="infra/kirocrew.yaml")
    ap.add_argument("--params")
    ap.add_argument("--stack", default="kirocrew")
    ap.add_argument("--limit", type=int, default=15000)
    ap.add_argument("--blocks", action="store_true")
    ap.add_argument("--dump")
    a = ap.parse_args()
    try:
        tpl = yaml.load(open(a.template), Loader=Loader)
        lt, ud = find_userdata(tpl)
        text = Ctx(tpl, load_params(a.params), a.stack).ev(ud)
        if not isinstance(text, str):
            raise ValueError("UserData did not render to a string")
    except Exception as e:  # a render failure must fail the guard, not pass it
        print("render-userdata: cannot render: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 2
    size = len(text.encode())
    if a.dump:
        open(a.dump, "w").write(text)
    if a.blocks:
        for name, n in blocks(text):
            print("%7d  %s" % (n, name))
    print("%s UserData rendered: %d bytes raw (EC2 limit 16384, guard %d)" % (lt, size, a.limit))
    if size > a.limit:
        print("FAIL: over the guard. Shrink the UserData; do not raise the limit.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

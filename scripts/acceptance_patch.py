"""Bounded, single-file acceptance changes against an exact base."""

import ast
from acceptance_policy import digest


def shape(node):
    return ast.dump(node, include_attributes=False)


def param_list(decorator):
    if (
        isinstance(decorator, ast.Call)
        and ast.unparse(decorator.func) == "pytest.mark.parametrize"
        and len(decorator.args) == 2
        and isinstance(decorator.args[1], (ast.List, ast.Tuple))
    ):
        return decorator.args[1]
    return None


def protected_shape(node):
    """Existing tests can only gain additional literal parameter cases."""
    if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
        for decorator in node.decorator_list:
            values = param_list(decorator)
            if values is not None:
                values.elts.clear()
    return shape(node)


def protect(old, new):
    before, after = ast.parse(old), ast.parse(new)
    names = set()
    for node in after.body:
        if hasattr(node, "name"):
            if node.name in names:
                raise ValueError("同名覆蓋")
            names.add(node.name)
    if len(after.body) < len(before.body):
        raise ValueError("刪除既有內容")
    for a, b in zip(before.body, after.body):
        if shape(a) == shape(b):
            continue
        if not (
            isinstance(a, ast.FunctionDef)
            and isinstance(b, ast.FunctionDef)
            and a.name.startswith("test_")
        ):
            raise ValueError("禁止修改共用內容")
        for left, right in zip(a.decorator_list, b.decorator_list, strict=True):
            x, y = param_list(left), param_list(right)
            if x and y:
                n = len(x.elts)
                if list(map(shape, x.elts)) != list(map(shape, y.elts[:n])):
                    raise ValueError("既有參數遭修改")
                for value in y.elts[n:]:
                    ast.literal_eval(value)
        if protected_shape(a) != protected_shape(b):
            raise ValueError("修改既有邏輯或門檻須人工裁決")
    for node in after.body[len(before.body) :]:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_c"):
            raise ValueError("只能追加測試函式")
        for decorator in node.decorator_list:
            if param_list(decorator) is None:
                raise ValueError("新測試只允許參數化裝飾器")
            for arg in decorator.args:
                ast.literal_eval(arg)
            if decorator.keywords:
                raise ValueError("參數化只允許常值")
        if (
            node.args.defaults
            or any(node.args.kw_defaults)
            or node.returns
            or any(
                arg.annotation
                for arg in ast.walk(node.args)
                if isinstance(arg, ast.arg)
            )
        ):
            raise ValueError("新增測試不得含收集時運算")
        if not any(isinstance(stmt, (ast.Assert, ast.With)) for stmt in ast.walk(node)):
            raise ValueError("新測試缺少斷言")


def apply(reply, ticket, path, old, ids):
    if (
        not isinstance(reply, dict)
        or set(reply) != {"ticket", "path", "base", "edits"}
        or reply["ticket"] != ticket
        or reply["path"] != path
        or reply["base"] != digest(old)
        or not isinstance(reply["edits"], list)
        or not reply["edits"]
    ):
        raise ValueError("Patch 票號、範圍、基底或格式錯誤")
    code = old
    for edit in reply["edits"]:
        if not isinstance(edit, dict) or set(edit) != {
            "id",
            "reason",
            "anchor",
            "insert",
        }:
            raise ValueError("Patch 欄位不完整")
        if (
            not all(isinstance(v, str) for v in edit.values())
            or edit["id"] not in ids
            or not edit["reason"].strip()
        ):
            raise ValueError("缺少原阻塞 ID 或修正理由")
        anchor, insert = edit["anchor"], edit["insert"]
        if not insert.strip() or (anchor and code.count(anchor) != 1):
            raise ValueError("插入點不唯一或內容為空")
        code = (
            code.replace(anchor, insert + anchor, 1)
            if anchor
            else code.rstrip() + "\n\n" + insert + "\n"
        )
    if shape(ast.parse(code)) == shape(ast.parse(old)):
        raise ValueError("沒有新增案例")
    protect(old, code)
    return code

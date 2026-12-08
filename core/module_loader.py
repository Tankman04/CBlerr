from pathlib import Path
from typing import Dict, Set, List, Any
import re
import pickle
from core.lexer import tokenize
from core.flux_parser import parse
from core.flux_ast import Program, ImportStmt, FromImportStmt, Variable

class ImportError(Exception):
    pass

def _fast_deepcopy(obj):
    return pickle.loads(pickle.dumps(obj, -1))

def _resolve_module_path(module_name: str, base_dir: Path) -> Path:
    p = Path(module_name)
    if not p.is_absolute():
        candidate = (base_dir / module_name)
    else:
        candidate = p
    if candidate.exists():
        return candidate.resolve()
    if not candidate.suffix:
        cand2 = candidate.with_suffix('.cbl')
        if cand2.exists():
            return cand2.resolve()
    raise ImportError(f"Imported file not found: {module_name} (from {base_dir})")

def _rewrite_qualified_access(node: Any, qualifiers: Set[str], prefix: str, exports: Set[str]):
    if node is None:
        return None
    if isinstance(node, list):
        for i, item in enumerate(node):
            node[i] = _rewrite_qualified_access(item, qualifiers, prefix, exports)
        return node
    if isinstance(node, str):
        stars, base = "", node
        while base.startswith('*'):
            stars += "*"
            base = base[1:]
        for q in qualifiers:
            if base.startswith(f"{q}.") and base[len(q) + 1:] in exports:
                return f"{stars}{prefix}__{base[len(q) + 1:]}"
        return node
    if not hasattr(node, '__dict__'):
        return node

    cname = node.__class__.__name__
    if cname == 'FieldAccess' and node.obj.__class__.__name__ == 'Variable':
        if node.obj.name in qualifiers and node.field in exports:
            return Variable(f"{prefix}__{node.field}", line=getattr(node, 'line', 0))

    for k, v in vars(node).items():
        if k == 'params' and isinstance(v, list):
            node.params = [(pn, _rewrite_qualified_access(pt, qualifiers, prefix, exports)) for pn, pt in v]
        elif k == 'fields' and isinstance(v, list):
            node.fields = [(fn, _rewrite_qualified_access(ft, qualifiers, prefix, exports)) for fn, ft in v]
        else:
            setattr(node, k, _rewrite_qualified_access(v, qualifiers, prefix, exports))
    return node

def inline_imports(program: Program, source_path: str | Path, cache: Dict[Path, Program] | None = None,
                   included: Set[Path] | None = None, stack: List[Path] | None = None) -> Program:
    if cache is None: cache = {}
    if included is None: included = set()
    if stack is None: stack = []

    src_path = Path(source_path).resolve()
    base_dir = src_path.parent

    funcs_names = {f.name for f in program.functions}
    structs_names = {s.name for s in program.structs}
    globals_names = {g.name for g in program.global_vars}

    imports = list(program.imports) if getattr(program, 'imports', None) else []
    new_imports = []

    for imp in imports:
        if imp is None or isinstance(imp, tuple):
            continue

        cname = imp.__class__.__name__

        if cname == 'ImportStmt':
            new_imports.append(imp) 
            module_name = imp.module_name
            mod_path = _resolve_module_path(module_name, base_dir)
            
            if mod_path in stack:
                path_chain = ' -> '.join(str(p) for p in stack + [mod_path])
                raise ImportError(f"Circular import detected: {path_chain}")

            if mod_path not in cache:
                src = Path(mod_path).read_text(encoding='utf-8')
                tokens = tokenize(src, str(mod_path))
                imported_prog = parse(tokens)
                inline_imports(imported_prog, mod_path, cache, set(), stack + [mod_path])
                cache[mod_path] = imported_prog
            
            imported_prog = _fast_deepcopy(cache[mod_path]) 

            exports = {f.name for f in imported_prog.functions if not getattr(f, 'is_extern', False)} | \
                      {s.name for s in imported_prog.structs} | \
                      {g.name for g in imported_prog.global_vars}
    
            prefix = re.sub(r'[^a-zA-Z0-9_]', '_', mod_path.stem)
            qualifiers = {prefix, mod_path.stem}
            imp_alias = getattr(imp, 'alias', None) or (imp.items if isinstance(getattr(imp, 'items', None), str) else None)
            if imp_alias:
                qualifiers.add(imp_alias)

            _rewrite_qualified_access(program.functions, qualifiers, prefix, exports)
            _rewrite_qualified_access(program.structs, qualifiers, prefix, exports)
            _rewrite_qualified_access(program.global_vars, qualifiers, prefix, exports)

            if mod_path in included: continue
            
            def rename_type(t):
                if isinstance(t, str):
                    stars, base = "", t
                    while base.startswith('*'):
                        stars += "*"
                        base = base[1:]
                    if base in exports:
                        return f"{stars}{prefix}__{base}"
                elif hasattr(t, 'name') and t.name in exports:
                    t.name = f"{prefix}__{t.name}"
                    if t.__class__.__name__ == 'GenericType':
                        t.args = [rename_type(a) for a in t.args]
                elif t.__class__.__name__ == 'GenericType':
                    t.args = [rename_type(a) for a in t.args]
                elif t.__class__.__name__ == 'PointerType':
                    t.base_type = rename_type(t.base_type)
                return t

            def rename_node(node):
                if isinstance(node, list):
                    for n in node: rename_node(n)
                elif hasattr(node, '__dict__'):
                    ncname = node.__class__.__name__
                    if ncname == 'Variable' and node.name in exports:
                        node.name = f"{prefix}__{node.name}"
                    if ncname == 'Assign' and isinstance(node.target, str) and node.target in exports:
                        node.target = f"{prefix}__{node.target}"
                    elif ncname == 'Call':
                        if isinstance(node.func_name, str) and node.func_name in exports:
                            node.func_name = f"{prefix}__{node.func_name}"
                        elif hasattr(node.func_name, 'name') and node.func_name.name in exports:
                            node.func_name.name = f"{prefix}__{node.func_name.name}"
                    
                    for k, v in vars(node).items():
                        if k in ('var_type', 'return_type', 'target_type', 'array_type') and v is not None:
                            setattr(node, k, rename_type(v))
                        elif ncname == 'SizeOf' and k == 'target' and v is not None:
                            setattr(node, k, rename_type(v))
                        elif k == 'type_args' and v is not None:
                            setattr(node, k, [rename_type(a) for a in v])
                        else:
                            rename_node(v)

            for f in imported_prog.functions:
                if getattr(f, 'is_extern', False):
                    if f.name not in funcs_names:
                        if f.params: f.params = [(pname, rename_type(ptype)) for pname, ptype in f.params]
                        f.return_type = rename_type(f.return_type)
                        program.functions.append(f)
                        funcs_names.add(f.name)
                    continue
                new_name = f"{prefix}__{f.name}"
                if new_name in funcs_names: continue
                f.name = new_name
                if f.params: f.params = [(pname, rename_type(ptype)) for pname, ptype in f.params]
                f.return_type = rename_type(f.return_type)
                rename_node(f.body)
                program.functions.append(f)
                funcs_names.add(f.name)

            for s in imported_prog.structs:
                new_name = f"{prefix}__{s.name}"
                if new_name in structs_names: continue
                s.name = new_name
                if isinstance(s.fields, list): s.fields = [(fname, rename_type(ftype)) for fname, ftype in s.fields]
                program.structs.append(s)
                structs_names.add(s.name)

            for g in imported_prog.global_vars:
                new_name = f"{prefix}__{g.name}"
                if new_name in globals_names: continue
                g.name = new_name
                g.var_type = rename_type(g.var_type)
                rename_node(g.value)
                program.global_vars.append(g)
                globals_names.add(g.name)

            included.add(mod_path)

        elif cname == 'FromImportStmt':
            new_imports.append(imp)
            module_name = imp.module_name
            mod_path = _resolve_module_path(module_name, base_dir)
            if mod_path in stack: raise ImportError(f"Circular import: {mod_path}")

            if mod_path not in cache:
                src = Path(mod_path).read_text(encoding='utf-8')
                imported_prog = parse(tokenize(src, str(mod_path)))
                inline_imports(imported_prog, mod_path, cache, set(), stack + [mod_path])
                cache[mod_path] = imported_prog
            
            imported_prog = _fast_deepcopy(cache[mod_path])
            requested = set(filter(None, imp.items or []))
            all_mod_exports = ({f.name for f in imported_prog.functions if not getattr(f, 'is_extern', False)}
                               | {s.name for s in imported_prog.structs}
                               | {g.name for g in imported_prog.global_vars})
            missing = requested - (all_mod_exports | {f.name for f in imported_prog.functions})
            if missing:
                missing_name = sorted(missing)[0]
                raise ImportError(f"Item '{missing_name}' not found in module {mod_path}")

            prefix = re.sub(r'[^a-zA-Z0-9_]', '_', mod_path.stem)
            internal_only = all_mod_exports - requested

            def rename_internal_type(t):
                if isinstance(t, str):
                    stars, base = "", t
                    while base.startswith('*'):
                        stars += "*"
                        base = base[1:]
                    if base in internal_only:
                        return f"{stars}{prefix}__{base}"
                elif hasattr(t, 'name') and t.name in internal_only:
                    t.name = f"{prefix}__{t.name}"
                    if t.__class__.__name__ == 'GenericType':
                        t.args = [rename_internal_type(a) for a in t.args]
                elif t.__class__.__name__ == 'GenericType':
                    t.args = [rename_internal_type(a) for a in t.args]
                elif t.__class__.__name__ == 'PointerType':
                    t.base_type = rename_internal_type(t.base_type)
                return t

            def rename_internal_node(node):
                if isinstance(node, list):
                    for n in node: rename_internal_node(n)
                elif hasattr(node, '__dict__'):
                    ncname = node.__class__.__name__
                    if ncname == 'Variable' and node.name in internal_only:
                        node.name = f"{prefix}__{node.name}"
                    if ncname == 'Assign' and isinstance(node.target, str) and node.target in internal_only:
                        node.target = f"{prefix}__{node.target}"
                    elif ncname == 'Call':
                        if isinstance(node.func_name, str) and node.func_name in internal_only:
                            node.func_name = f"{prefix}__{node.func_name}"
                        elif hasattr(node.func_name, 'name') and node.func_name.name in internal_only:
                            node.func_name.name = f"{prefix}__{node.func_name.name}"
                    for k, v in vars(node).items():
                        if k in ('var_type', 'return_type', 'target_type', 'array_type') and v is not None:
                            setattr(node, k, rename_internal_type(v))
                        elif ncname == 'SizeOf' and k == 'target' and v is not None:
                            setattr(node, k, rename_internal_type(v))
                        elif k == 'type_args' and v is not None:
                            setattr(node, k, [rename_internal_type(a) for a in v])
                        else:
                            rename_internal_node(v)

            for f in imported_prog.functions:
                if getattr(f, 'is_extern', False):
                    if f.name not in funcs_names:
                        program.functions.append(f)
                        funcs_names.add(f.name)
                    continue
                target_name = f.name if f.name in requested else f"{prefix}__{f.name}"
                if target_name in funcs_names: continue
                f.name = target_name
                if f.params: f.params = [(pname, rename_internal_type(ptype)) for pname, ptype in f.params]
                f.return_type = rename_internal_type(f.return_type)
                rename_internal_node(f.body)
                program.functions.append(f)
                funcs_names.add(target_name)

            for s in imported_prog.structs:
                target_name = s.name if s.name in requested else f"{prefix}__{s.name}"
                if target_name in structs_names: continue
                s.name = target_name
                if isinstance(s.fields, list): s.fields = [(fname, rename_internal_type(ftype)) for fname, ftype in s.fields]
                program.structs.append(s)
                structs_names.add(target_name)

            for g in imported_prog.global_vars:
                target_name = g.name if g.name in requested else f"{prefix}__{g.name}"
                if target_name in globals_names: continue
                g.name = target_name
                g.var_type = rename_internal_type(g.var_type)
                rename_internal_node(g.value)
                program.global_vars.append(g)
                globals_names.add(target_name)

    program.imports = new_imports
    return program

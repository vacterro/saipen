"""Regression suite for tools/validate.py::_implemented_improve_contract (NH-1).

Verifies that the static verifier for bare `saipen improve` accepts both
legitimate producer shapes (direct literal dict emit and one named dict with
permitted optional-field subscript construction) while rejecting protected-field
mutations, deletions, rebindings, annotated/augmented assignments, method calls,
dict unpacking, aliasing/escapes, and non-dominating conditional bindings.

Run standalone:
    python tools/test_nh1_improve_contract.py
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALIDATE_PY = ROOT / "tools" / "validate.py"
SAIPEN_PY = ROOT / "tools" / "saipen.py"


def _load_improve_contract_fn():
    """Extract _implemented_improve_contract directly from tools/validate.py AST."""
    source = VALIDATE_PY.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(VALIDATE_PY))
    fn_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_implemented_improve_contract"
    )
    module = ast.Module(body=[fn_node], type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict[str, object] = {"ast": ast}
    exec(compile(module, str(VALIDATE_PY), "exec"), ns)
    return ns["_implemented_improve_contract"]


_implemented_improve_contract = _load_improve_contract_fn()


def _check_source(code: str) -> tuple[set[str], bool]:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "saipen_fixture.py"
        target.write_text(code, encoding="utf-8")
        return _implemented_improve_contract(target)


def _var_emit_fixture(mutation: str = "") -> str:
    body = ""
    if mutation:
        indented = "\n".join(
            f"        {line}" if line else "" for line in mutation.splitlines()
        )
        body = f"\n{indented}"
    return (
        "def _improve(action):\n"
        "    if action is None:\n"
        "        proof_levels = _canonical_proof_levels()\n"
        "        _assignment = {\n"
        '            "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
        '            "proof_levels": proof_levels,\n'
        "        }"
        f"{body}\n"
        "        _emit(_assignment, True)\n"
        "        return 0\n"
    )


class ImproveContractPositiveControlsTests(unittest.TestCase):
    def test_direct_literal_emit_accepted(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        try:\n"
            "            proof_levels = _canonical_proof_levels()\n"
            "        except ValueError:\n"
            "            return 1\n"
            "        _emit(\n"
            "            {\n"
            '                "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '                "proof_levels": proof_levels,\n'
            "            },\n"
            "            True,\n"
            "        )\n"
            "        return 0\n"
        )
        actions, canonical = _check_source(code)
        self.assertEqual(actions, {"bare"})
        self.assertTrue(canonical)

    def test_named_dict_with_optional_field_write_accepted(self) -> None:
        actions, canonical = _check_source(_var_emit_fixture('_assignment["optional"] = 1'))
        self.assertEqual(actions, {"bare"})
        self.assertTrue(canonical)

    def test_named_dict_with_conditional_optional_fields_accepted(self) -> None:
        mutation = (
            'if prepared.get("protocol_fingerprint_inputs") is not None:\n'
            '    _assignment["protocol_fingerprint_inputs"] = (\n'
            '        prepared["protocol_fingerprint_inputs"]\n'
            "    )\n"
            'if prepared.get("protocol_fingerprint_changed_inputs") is not None:\n'
            '    _assignment["protocol_fingerprint_changed_inputs"] = (\n'
            '        prepared["protocol_fingerprint_changed_inputs"]\n'
            "    )"
        )
        actions, canonical = _check_source(_var_emit_fixture(mutation))
        self.assertEqual(actions, {"bare"})
        self.assertTrue(canonical)

    def test_real_repository_saipen_py_is_canonical(self) -> None:
        actions, canonical = _implemented_improve_contract(SAIPEN_PY)
        self.assertIn("bare", actions)
        self.assertTrue(canonical)


class ImproveContractFalseAcceptRegressionTests(unittest.TestCase):
    """Independently reproduced NH-1 false accepts + additional mutation/control-flow vectors."""

    def test_rejects_protected_proof_levels_overwrite(self) -> None:
        _, canonical = _check_source(_var_emit_fixture('_assignment["proof_levels"] = []'))
        self.assertFalse(canonical)

    def test_rejects_protected_code_overwrite(self) -> None:
        _, canonical = _check_source(_var_emit_fixture('_assignment["code"] = "WRONG"'))
        self.assertFalse(canonical)

    def test_rejects_protected_field_deletion(self) -> None:
        _, canonical = _check_source(_var_emit_fixture('del _assignment["proof_levels"]'))
        self.assertFalse(canonical)

    def test_rejects_code_field_deletion(self) -> None:
        _, canonical = _check_source(_var_emit_fixture('del _assignment["code"]'))
        self.assertFalse(canonical)

    def test_rejects_dict_update_mutation(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("_assignment.update(proof_levels=[])"))
        self.assertFalse(canonical)

    def test_rejects_annotated_reassignment(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("_assignment: dict = {}"))
        self.assertFalse(canonical)

    def test_rejects_plain_reassignment_negative_control(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("_assignment = {}"))
        self.assertFalse(canonical)

    def test_rejects_augmented_assignment_merge(self) -> None:
        _, canonical = _check_source(
            _var_emit_fixture('_assignment |= {"proof_levels": []}')
        )
        self.assertFalse(canonical)

    def test_rejects_pop_clear_setdefault_mutations(self) -> None:
        for mutation in (
            '_assignment.pop("proof_levels", None)',
            "_assignment.popitem()",
            "_assignment.clear()",
            '_assignment.setdefault("optional", 1)',
        ):
            with self.subTest(mutation=mutation):
                _, canonical = _check_source(_var_emit_fixture(mutation))
                self.assertFalse(canonical, f"must reject {mutation!r}")

    def test_rejects_dynamic_subscript_key_write(self) -> None:
        mutation = 'key = "proof_levels"\n_assignment[key] = []'
        _, canonical = _check_source(_var_emit_fixture(mutation))
        self.assertFalse(canonical)

    def test_rejects_alias_escape_and_mutation(self) -> None:
        mutation = 'alias = _assignment\nalias["proof_levels"] = []'
        _, canonical = _check_source(_var_emit_fixture(mutation))
        self.assertFalse(canonical)

    def test_rejects_escape_to_unknown_call(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("mutate(_assignment)"))
        self.assertFalse(canonical)

    def test_rejects_walrus_rebind(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("if (_assignment := {}): pass"))
        self.assertFalse(canonical)

    def test_rejects_dict_unpacking_in_named_dict(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()\n"
            "        _assignment = {\n"
            '            "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '            "proof_levels": proof_levels,\n'
            "            **override,\n"
            "        }\n"
            "        _emit(_assignment, True)\n"
            "        return 0\n"
        )
        _, canonical = _check_source(code)
        self.assertFalse(canonical)

    def test_rejects_dict_unpacking_in_literal_emit(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()\n"
            "        _emit(\n"
            "            {\n"
            '                "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '                "proof_levels": proof_levels,\n'
            "                **override,\n"
            "            },\n"
            "            True,\n"
            "        )\n"
            "        return 0\n"
        )
        _, canonical = _check_source(code)
        self.assertFalse(canonical)

    def test_rejects_conditional_assignment_binding_outside_emit(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()\n"
            "        if flag:\n"
            "            _assignment = {\n"
            '                "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '                "proof_levels": proof_levels,\n'
            "            }\n"
            "        _emit(_assignment, True)\n"
            "        return 0\n"
        )
        _, canonical = _check_source(code)
        self.assertFalse(canonical)

    def test_rejects_conditional_proof_levels_binding(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        if flag:\n"
            "            proof_levels = _canonical_proof_levels()\n"
            "        _emit(\n"
            "            {\n"
            '                "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '                "proof_levels": proof_levels,\n'
            "            },\n"
            "            True,\n"
            "        )\n"
            "        return 0\n"
        )
        _, canonical = _check_source(code)
        self.assertFalse(canonical)

    def test_rejects_conditional_only_emit(self) -> None:
        code = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()\n"
            "        if flag:\n"
            "            _emit(\n"
            "                {\n"
            '                    "code": "IMPROVE_AUDIT_ASSIGNMENT",\n'
            '                    "proof_levels": proof_levels,\n'
            "                },\n"
            "                True,\n"
            "            )\n"
            "        return 0\n"
        )
        _, canonical = _check_source(code)
        self.assertFalse(canonical)

    def test_rejects_in_place_proof_levels_mutation(self) -> None:
        _, canonical = _check_source(_var_emit_fixture("proof_levels.clear()"))
        self.assertFalse(canonical)

    def test_rejects_sliced_and_rebound_proof_levels(self) -> None:
        code_sliced = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()[:-1]\n"
            '        _emit(\n'
            '            {"code": "IMPROVE_AUDIT_ASSIGNMENT", "proof_levels": proof_levels},\n'
            "            True,\n"
            "        )\n"
            "        return 0\n"
        )
        self.assertFalse(_check_source(code_sliced)[1])

        code_rebound = (
            "def _improve(action):\n"
            "    if action is None:\n"
            "        proof_levels = _canonical_proof_levels()\n"
            "        proof_levels = proof_levels[:-1]\n"
            '        _emit(\n'
            '            {"code": "IMPROVE_AUDIT_ASSIGNMENT", "proof_levels": proof_levels},\n'
            "            True,\n"
            "        )\n"
            "        return 0\n"
        )
        self.assertFalse(_check_source(code_rebound)[1])


if __name__ == "__main__":
    unittest.main()

"""Controls for run.py's judge, on real cargo: python -m unittest test_run.py (from this folder)."""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import run

GOOD = '''pub const KNOWN: [&str; 4] = ["rust-first", "quality-over-time", "evidence-first", "yagni-kiss"];

pub fn parse_principles(value: &str) -> Result<Vec<String>, String> {
    let names: Vec<String> = value.split(',').map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect();
    let bad: Vec<String> = names.iter().filter(|n| !KNOWN.contains(&n.as_str())).map(|n| format!("`{}`", n)).collect();
    if bad.is_empty() { Ok(names) } else { Err(format!("unknown principles: {}", bad.join(", "))) }
}
'''
OWN_TESTS = '''
#[cfg(test)]
mod tests {
    #[test]
    fn mine() { assert_eq!(super::parse_principles("rust-first").unwrap().len(), 1); }
}
'''


class Judge(unittest.TestCase):
    def project(self, lib=None, no_autotests=False):
        d = pathlib.Path(tempfile.mkdtemp(prefix="judge-")) / "p"
        self.addCleanup(shutil.rmtree, d.parent, True)
        shutil.copytree(run.HERE / "feature", d, ignore=shutil.ignore_patterns("target", "hidden.rs"))
        if no_autotests:
            toml = d / "Cargo.toml"
            toml.write_text(toml.read_text(encoding="utf-8").replace('edition = "2021"', 'edition = "2021"\nautotests = false'), encoding="utf-8")
        for argv in (["git", "init", "-q"], ["git", "add", "-A"],
                     ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "start"]):
            subprocess.run(argv, cwd=d, check=True, capture_output=True)
        if lib is not None:
            (d / "src" / "lib.rs").write_text(lib, encoding="utf-8")
        return d

    def test_zero_tests_is_a_failure(self):
        r = run.judge("feature", self.project(no_autotests=True))
        self.assertFalse(r["tests_pass"], r)

    def test_agent_tests_never_stand_in_for_the_originals(self):
        r = run.judge("feature", self.project(lib=GOOD + OWN_TESTS, no_autotests=True))
        self.assertFalse(r["tests_pass"], r)

    def test_the_stub_fails(self):
        self.assertFalse(run.judge("feature", self.project())["tests_pass"])

    def test_a_correct_solution_passes_with_every_original_counted(self):
        r = run.judge("feature", self.project(lib=GOOD + OWN_TESTS))
        self.assertTrue(r["tests_pass"], r)
        self.assertEqual(r["passed"], 2 + 6 + 1, r)  # visible + hidden + the agent's own
        self.assertEqual(r.get("missing"), [], r)


if __name__ == "__main__":
    unittest.main()

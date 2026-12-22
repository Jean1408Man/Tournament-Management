"""experiments/tools/raft_check.py: la revisión de los logs de consenso detecta lo que debe."""

import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "raft_check", Path(__file__).parents[2] / "experiments" / "tools" / "raft_check.py")
raft_check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(raft_check)


def write(folder, node, messages):
    (folder / "logs").mkdir(exist_ok=True)
    lines = [json.dumps({"logger": "tournament_management.consensus.node", "message": m})
             for m in messages]
    (folder / "logs" / f"tm-coordinator-{node}.log").write_text("\n".join(lines) + "\n")


def test_a_consistent_history_passes(tmp_path, capsys):
    write(tmp_path, 1, ["Líder elegido en el término 3", "Aplicada la entrada 1 del término 3"])
    write(tmp_path, 2, ["Término 3 adoptado", "Aplicada la entrada 1 del término 3"])
    assert raft_check.main(str(tmp_path)) == 0
    assert "FALLO" not in capsys.readouterr().out


def test_two_leaders_in_one_term_fail(tmp_path, capsys):
    write(tmp_path, 1, ["Líder elegido en el término 4"])
    write(tmp_path, 2, ["Líder elegido en el término 4"])
    assert raft_check.main(str(tmp_path)) == 1
    assert "dos líderes" in capsys.readouterr().out


def test_the_same_entry_with_different_terms_fails(tmp_path, capsys):
    write(tmp_path, 1, ["Aplicada la entrada 7 del término 2"])
    write(tmp_path, 2, ["Aplicada la entrada 7 del término 3"])
    assert raft_check.main(str(tmp_path)) == 1
    assert "términos distintos" in capsys.readouterr().out


def test_missing_logs_fail_instead_of_passing_silently(tmp_path):
    assert raft_check.main(str(tmp_path)) == 1


def test_replacing_unapplied_entries_passes_and_is_reported(tmp_path, capsys):
    write(tmp_path, 1, ["Aplicada la entrada 1 del término 2",
                        "Sustituidas las entradas 2 a 3 por las del líder del término 3",
                        "Aplicada la entrada 2 del término 3"])
    assert raft_check.main(str(tmp_path)) == 0
    assert "coordinator-1 desde 2" in capsys.readouterr().out


def test_replacing_an_applied_entry_fails(tmp_path, capsys):
    write(tmp_path, 1, ["Aplicada la entrada 2 del término 2",
                        "Sustituidas las entradas 2 a 2 por las del líder del término 3"])
    assert raft_check.main(str(tmp_path)) == 1
    assert "ninguna entrada aplicada" in capsys.readouterr().out

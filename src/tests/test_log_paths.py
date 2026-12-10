import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.LoggerAdapter import LoggerManager
from src.Transformer import run_transform_chain


class LogPathTests(unittest.TestCase):
    def test_switch_directory_closes_old_handlers(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            LoggerManager.init(a)
            logger = LoggerManager.get_logger("sql")
            old = logger.handlers[0]
            logger.info("first")
            LoggerManager.init(b)
            logger.info("second")
            self.assertTrue(old.stream.closed)
            self.assertEqual((a / "sql/sql.log").read_text(), "first\n")
            self.assertEqual((b / "sql/sql.log").read_text(), "second\n")
            self.assertEqual(len(logger.handlers), 1)

    def test_round_backups_follow_paths_and_preserve_other_experiment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            other = root / "other.log"
            other.write_text("keep")
            sampler = Mock()
            sampler.pick_n.return_value = [{"file_name": "test"}]

            def chain(*args, **kwargs):
                self.assertEqual(kwargs["backup_dir"], str(root / "backup"))
                LoggerManager.get_logger("mismatch").error("test report")
                return [], True

            with patch("src.Transformer.SpecimenSampler", return_value=sampler), patch(
                "src.Transformer.transform_one_chain", side_effect=chain
            ):
                run_transform_chain(
                    "unused",
                    max_iters_one_iteration=1,
                    chain_length=1,
                    log_dir=root / "current",
                    backup_dir=root / "backup",
                    jump_path="",
                )
            self.assertEqual(other.read_text(), "keep")
            for i in range(20):
                self.assertTrue((root / "backup" / f"iteration_{i}" / "sampler0.txt").is_file())
                self.assertIn(
                    "test report", (root / "backup" / f"iteration_{i}" / "mismatch.log").read_text()
                )
            self.assertTrue((root / "current" / "samplers" / "sampler0.txt").is_file())

    def test_nested_paths_rejected_before_logs_are_cleared(self):
        with self.assertRaises(ValueError):
            run_transform_chain("unused", log_dir="/tmp/run", backup_dir="/tmp/run/backup")

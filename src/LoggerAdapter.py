import logging
import os


class LineRotatingFileHandler(logging.Handler):
    def __init__(self, filename, max_lines=100000, backup_count=100, encoding="utf-8"):
        super().__init__()

        self.filename = filename
        self.max_lines = max_lines
        self.backup_count = backup_count
        self.encoding = encoding

        self.line_count = 0

        if os.path.exists(filename):
            with open(filename, "r", encoding=encoding) as f:
                self.line_count = sum(1 for _ in f)

        self.stream = open(filename, "a", encoding=encoding)

    def emit(self, record):
        msg = self.format(record)

        self.stream.write(msg + "\n")
        self.stream.flush()

        self.line_count += 1

        if self.line_count >= self.max_lines:
            self.rotate()

    def rotate(self):
        self.stream.close()

        for i in range(self.backup_count, 0, -1):
            src = f"{self.filename}{i}"
            dst = f"{self.filename}{i+1}"

            if os.path.exists(src):
                os.rename(src, dst)

        if os.path.exists(self.filename):
            os.rename(self.filename, f"{self.filename}1")

        self.stream = open(self.filename, "w", encoding=self.encoding)

        self.line_count = 0

    def close(self):
        if self.stream:
            self.stream.close()
        super().close()


class MismatchIDFilter(logging.Filter):
    counter = 0

    def filter(self, record):
        MismatchIDFilter.counter += 1
        record.mismatch_id = MismatchIDFilter.counter
        return True


class LoggerManager:
    _initialized = False
    _loggers = {}

    @staticmethod
    def init(log_dir="logs"):
        log_dir = os.fspath(log_dir)
        for logger in LoggerManager._loggers.values():
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for log_filter in list(logger.filters):
                if isinstance(log_filter, MismatchIDFilter):
                    logger.removeFilter(log_filter)

        if os.path.exists(log_dir):
            for root, dirs, files in os.walk(log_dir):
                for file in files:
                    os.remove(os.path.join(root, file))

        os.makedirs(log_dir, exist_ok=True)
        os.makedirs(log_dir + "/sql", exist_ok=True)
        sql_logger = logging.getLogger("sql")
        sql_logger.setLevel(logging.INFO)
        sql_fh = LineRotatingFileHandler(
            os.path.join(log_dir, "sql/sql.log"), max_lines=100000, backup_count=100
        )
        sql_fh.setFormatter(logging.Formatter("%(message)s"))
        sql_logger.addHandler(sql_fh)
        sql_logger.propagate = False
        LoggerManager._loggers["sql"] = sql_logger

        mismatch_logger = logging.getLogger("mismatch")
        mismatch_logger.setLevel(logging.INFO)
        mismatch_fh = logging.FileHandler(os.path.join(log_dir, "mismatch.log"), encoding="utf-8")
        mismatch_fh.setFormatter(logging.Formatter("[%(mismatch_id)d] %(message)s"))
        mismatch_logger.addHandler(mismatch_fh)
        mismatch_logger.addFilter(MismatchIDFilter())
        LoggerManager._loggers["mismatch"] = mismatch_logger

        parse_error_logger = logging.getLogger("parse_error")
        parse_error_logger.setLevel(logging.INFO)
        parse_error_fh = logging.FileHandler(
            os.path.join(log_dir, "parse_error.log"), encoding="utf-8"
        )
        parse_error_fh.setFormatter(logging.Formatter("[%(mismatch_id)d] %(message)s"))
        parse_error_logger.addHandler(parse_error_fh)
        parse_error_logger.addFilter(MismatchIDFilter())
        LoggerManager._loggers["parse_error"] = parse_error_logger

        LoggerManager._initialized = True

    @staticmethod
    def get_logger(name: str) -> logging.Logger:
        if not LoggerManager._initialized:
            LoggerManager.init()
        return LoggerManager._loggers[name]

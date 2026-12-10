import os
import sqlite3

import logging
import threading

from src.extractor.mysql.mysql_connection import MySQLConnection


def trim_query(query):
    MAX_QUERY_LEN = 100
    return (query[:MAX_QUERY_LEN] + "... [truncated]") if len(query) > MAX_QUERY_LEN else query


class Sqlite3Connection:

    def __init__(
        self,
        db_path="testdir/temp_test.db",
        fresh_db=False,
        without_timeout=False,
        logger=logging.getLogger(__name__),
    ):
        self.db_path = db_path
        self.without_timeout = without_timeout
        self.logger = logger
        if fresh_db and os.path.exists(db_path):
            os.remove(db_path)

            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = db_path + suffix
                if os.path.isfile(sidecar):
                    os.remove(sidecar)
        if without_timeout:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        else:
            self.conn = sqlite3.connect(self.db_path)

    def get_type():
        return "sqlite"

    def execute_query_and_catch_error(self, query):
        cursor = self.conn.cursor()
        try:
            cursor.execute(query)
            return cursor.fetchall()
        except sqlite3.Error as e:
            raise

    def execute_query_without_logger(self, query):
        cursor = self.conn.cursor()
        try:
            cursor.execute(query)
            return cursor.fetchall()
        except sqlite3.Error as e:
            return "bad query"

    def execute_query(self, query):
        cursor = self.conn.cursor()
        try:
            cursor.execute(query)

            return cursor.fetchall()
        except sqlite3.Error as e:
            if query == "ANALYZE":
                pass
            return "bad query"

    def execute_query_and_get_column_names(self, query):
        logger = logging.getLogger(__name__)
        cursor = self.conn.cursor()
        try:
            cursor.execute(query)
            rows = cursor.fetchall()
            column_names = [desc[0] for desc in cursor.description]
            logger.info(f"Query executed successfully: {trim_query(query)}")

            return rows, column_names
        except sqlite3.Error as e:
            logger.error(f"Error when executing query: {trim_query(query)}, Error: {e}")
            return "bad query"

    def execute_query_without_timeout(self, query, timeout_sec=5):
        result = {"status": None, "result": None}

        def executor():
            try:
                cursor = self.conn.cursor()
                print("current sql: {}".format(query))
                cursor.execute(query)
                if cursor.description is not None:
                    result["result"] = cursor.fetchall()
                else:
                    result["result"] = []
                result["status"] = "ok"
                print(f"Query executed successfully: {trim_query(query)}")
            except sqlite3.Error as e:
                result["status"] = "error"
                result["error"] = str(e)
                print(f"Error when executing query: {trim_query(query)}, Error: {e}")

        t = threading.Thread(target=executor)
        t.start()
        t.join(timeout=timeout_sec)
        if t.is_alive():
            self.conn.interrupt()
            t.join(1)
            result["status"] = "timeout"
        return result

    def execute_query_and_get_column_names_without_timeout(self, query, timeout_sec=5):
        logger = logging.getLogger(__name__)
        result = {"status": None, "result": None, "column_names": None}

        def executor():
            try:
                cursor = self.conn.cursor()
                cursor.execute(query)
                result["result"] = cursor.fetchall()
                result["column_names"] = [desc[0] for desc in cursor.description]
                result["status"] = "ok"
                logger.info("successfully executed query: {}".format(trim_query(query)))
                print(f"Query executed successfully: {trim_query(query)}")
            except sqlite3.Error as e:
                result["status"] = "error"
                result["error"] = str(e)
                logger.error("failed to execute query: {}, Error: {}".format(trim_query(query), e))
                print(f"Error when executing query: {trim_query(query)}, Error: {e}")

        t = threading.Thread(target=executor)
        t.start()
        t.join(timeout=timeout_sec)
        if t.is_alive():
            self.conn.interrupt()
            t.join(1)
            result["status"] = "timeout"
            logger.error(
                "exceeded timeout when execute: {}, timeout limit: {}".format(
                    trim_query(query), timeout_sec
                )
            )
        return result

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()

    def reset_db(self):
        self.conn.close()
        os.remove(self.db_path)
        if self.without_timeout:
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        else:
            self.conn = sqlite3.connect(self.db_path)
        logger = logging.getLogger(__name__)
        logger.info("successfully reset db")
        print("successfully reset db")

    def close_connection(self):
        self.conn.close()
        os.remove(self.db_path)


class ConnectionPool:
    def __init__(self, path="./extractor/testdir", logger=None, db_type="sqlite", server=None):
        self.connections = {}
        self.alias_list = []
        self.path = path
        self.logger = logger
        self.db_type = db_type
        self.server = server

    def create_new_connection(self, alias: str):
        if self.db_type == "sqlite":
            os.makedirs(self.path, exist_ok=True)
            connection = Sqlite3Connection(
                os.path.join(self.path, alias + ".db"),
                fresh_db=True,
                without_timeout=True,
                logger=self.logger,
            )
        elif self.db_type == "mysql":
            connection = MySQLConnection(self.server)
            connection.connect()
        else:
            raise ValueError(f"Unknown connection type: {self.db_type}")
        self.connections[alias] = connection
        self.alias_list.append(alias)
        return connection

    def execute_query_use_alias(self, query: str, alias: str):
        return self.connections[alias].execute_query(query)

    def delete_all(self):
        for alias in self.alias_list:
            self.connections[alias].close()

        self.connections.clear()
        self.alias_list.clear()

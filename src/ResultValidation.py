import logging
from collections import Counter


class ResultValidationHelper:

    @staticmethod
    def result_validation(
        orig_result: list,
        target_result: list,
        orig_query: str,
        target_query: str,
        iteration_count: int,
    ):

        if len(orig_result) != len(target_result):
            assertion_message = """Exception found in sampler{}. The size of the result sets mismatch ({} and {})!
            First query: \"{}\", whose cardinality is: {}
            Second query: \"{}\", whose cardinality is: {}""".format(
                iteration_count,
                len(orig_result),
                len(target_result),
                orig_query,
                len(orig_result),
                target_query,
                len(target_result),
            )
            raise AssertionError(assertion_message)
        orig_result_iterative_set = [tuple(row) for row in orig_result]
        target_result_iterative_set = [tuple(row) for row in target_result]
        orig_result_counter = Counter(orig_result_iterative_set)
        target_result_counter = Counter(target_result_iterative_set)
        if orig_result_counter != target_result_counter:
            missing_in_target = list((orig_result_counter - target_result_counter).elements())
            missing_in_orig = list((target_result_counter - orig_result_counter).elements())
            assertion_message = """Exception found in sampler{}. The content of the result sets mismatch!
            First query : \"{}\"; It missing: \"{}\";
            Second query : \"{}\"; It missing: \"{}\"""".format(
                iteration_count, orig_query, missing_in_orig, target_query, missing_in_target
            )
            raise AssertionError(assertion_message)

        return

    @staticmethod
    def normalize_sqlite_error(err_msg: str) -> str:
        if err_msg is None:
            return None

        if ":" in err_msg:
            return err_msg.split(":")[0].strip()

        return " ".join(err_msg.split()[:3]).strip()

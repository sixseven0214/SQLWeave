import random

from typing import List
import json


class Specimen:

    def __init__(self, specimen_json: dict) -> None:

        self.specimen_id = ""
        self.data_modify = []
        self.data_retrieve = ""
        self.retrieve_result = []
        self.result_types = []
        self.result_lines = 0
        self.result_columns = 0
        self.has_result = False
        self.use_wildcard = False
        self.file_name = ""

        self.data_retrieve_list = []

        if specimen_json is None:
            return

        if "data_modify" in specimen_json:
            self.data_modify = specimen_json["data_modify"]
        else:
            raise ValueError("Specimen must have a data_modify")

        if "data_retrieve" in specimen_json:
            self.data_retrieve = specimen_json["data_retrieve"]
        else:
            raise ValueError("Specimen must have a data_retrieve")

        if "data_retrieve_list" in specimen_json:
            self.data_retrieve_list = specimen_json["data_retrieve_list"]

        if "retrieve_result" in specimen_json:
            self.retrieve_result = specimen_json["retrieve_result"]
        if "result_types" in specimen_json:
            self.result_types = specimen_json["result_types"]
        if "result_lines" in specimen_json:
            self.result_lines = specimen_json["result_lines"]

        if "result_columns" in specimen_json:
            self.result_columns = specimen_json["result_columns"]

        if "column_names" in specimen_json:
            self.column_names = specimen_json["column_names"]
            self.use_wildcard = True

        if "file_name" in specimen_json:
            self.file_name = specimen_json["file_name"]

    def to_json(self):
        result = {
            "data_modify": self.data_modify,
            "data_retrieve_list": self.data_retrieve_list,
            "data_retrieve": self.data_retrieve,
            "retrieve_result": self.retrieve_result,
            "result_columns": self.result_columns,
            "result_lines": self.result_lines,
            "result_types": self.result_types,
            "file_name": self.file_name,
        }
        if self.use_wildcard:
            result["column_names"] = self.column_names
            return result
        else:
            return result

    def set_data_modify(self, modify: List[str]):
        self.data_modify = modify

    def append_data_modify(self, modify: str):
        self.data_modify.append(modify)

    def add_data_retrieve(self, retrieve: str):
        if retrieve not in self.data_retrieve_list:
            self.data_retrieve_list.append(retrieve)

    def get_data_retrieve_i(self, i: int):
        return self.data_retrieve_list[i]

    def get_random_data_retrieve(self):
        return random.choice(self.data_retrieve_list)

    def get_data_reteieve_list(self):
        return self.data_retrieve_list

    def set_data_retrieve(self, retrieve: str):
        self.data_retrieve = retrieve

    def set_retrieval_result(self, result: List[str]):
        self.retrieve_result = result

    def set_result_types(self, result_types):
        self.result_types = result_types

    def set_result_lines(self, result_lines: int):
        self.result_lines = result_lines

    def set_result_columns(self, result_columns: int):
        self.result_columns = result_columns

    def set_column_names(self, column_names: List[str]):
        self.column_names = column_names

    def get_result_and_type(self):
        return self.retrieve_result, self.result_types


class SpecimenSampler:
    def __init__(self, path, sample_size=1000, jump_path=None, per_file_cap=None):
        self.sample_pool = []
        self.source_count = 0
        self.sample_size = sample_size
        self.jump_files = set()

        self.per_file_cap = per_file_cap

        if jump_path:
            with open(jump_path, "r", encoding="utf-8") as jf:
                self.jump_files = set(line.strip() for line in jf if line.strip())

        self._load_sample_pool(path)

    def _load_sample_pool(self, path):
        file_buffers = {}
        file_counts = {}

        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Invalid JSON in {path}: {error}") from error

                file_name = obj.get("file_name", "N/A")

                if file_name in self.jump_files:
                    continue

                file_counts[file_name] = file_counts.get(file_name, 0) + 1

                if file_name not in file_buffers:
                    file_buffers[file_name] = []

                buf = file_buffers[file_name]

                if self.per_file_cap is None or len(buf) < self.per_file_cap:
                    buf.append(line)

        file_names = list(file_buffers.keys())
        random.shuffle(file_names)
        n_files = len(file_names)

        if n_files == 0:
            self.sample_pool = []
            return

        base_quota = self.sample_size // n_files
        remainder = self.sample_size % n_files

        sample = []

        for i, file_name in enumerate(file_names):
            pool = file_buffers[file_name]

            quota = base_quota + (1 if i < remainder else 0)
            quota = min(quota, len(pool))

            if quota > 0:
                sample.extend(random.sample(pool, quota))

        if len(sample) < self.sample_size:
            remaining = []

            for fn, pool in file_buffers.items():
                for line in pool:
                    remaining.append(line)

            chosen = set(sample)
            remaining = [x for x in remaining if x not in chosen]

            if remaining:
                sample.extend(
                    random.sample(remaining, min(self.sample_size - len(sample), len(remaining)))
                )

        self.sample_pool = sample
        self.source_count = len({json.loads(line).get("file_name", "") for line in sample})

        print(f"[Sampler] Loaded sample pool size: {len(self.sample_pool)}")
        print(f"[Sampler] File count: {len(file_buffers)}")

    def pick(self):
        line = random.choice(self.sample_pool)
        return Specimen(json.loads(line))

    def pick_n(self, n):
        if n > self.source_count:
            raise ValueError(
                f"Requested {n} sources, but the sample pool has {self.source_count}. Reduce --sample-count."
            )
        picked_n = []
        picked_n_file_names = set()
        while len(picked_n) < n:
            selected_specimen = Specimen(json.loads(random.choice(self.sample_pool)))
            if selected_specimen.file_name not in picked_n_file_names:
                picked_n.append(selected_specimen)
                picked_n_file_names.add(selected_specimen.file_name)

        return picked_n

    def get_sample_pool(self):
        return self.sample_pool

"""The callers of ``load_tasks_api.py`` (run by Locust, not by itself)."""

from __future__ import annotations

import json
import os
import random
import uuid
from typing import Any

from locust import HttpUser, events, task  # type: ignore[import-not-found]

told = {"created": 0, "completed": 0}


class Caller(HttpUser):
    def on_start(self) -> None:
        # Signed by load_tasks_api.py for its own throwaway server.
        self.client.headers["Authorization"] = f"Bearer {os.environ['LOAD_BEARER']}"
        self.mine: list[str] = []
        self.create()

    def call(self, method: str, path: str, expected: int, **options: Any) -> Any:
        """Locust counts every 2xx as a success; here only ``expected`` is one."""
        with self.client.request(
            method, path, catch_response=True, **options
        ) as answer:
            if answer.status_code != expected:
                answer.failure(f"answered {answer.status_code}, not {expected}")
        return answer

    @task(3)
    def create(self) -> None:
        retry_id = str(uuid.uuid4())
        body = {"title": f"load {retry_id}", "due_date": "2026-12-31"}
        headers = {"Idempotency-Key": retry_id}
        made = self.call(
            "POST", "/v1/tasks", 201, json=body, headers=headers, name="write create"
        )
        if made.status_code != 201:
            return
        told["created"] += 1
        self.mine.append(made.json()["id"])
        if random.random() < 0.2:  # a caller that did not hear the answer asks again
            with self.client.post(
                "/v1/tasks",
                json=body,
                headers=headers,
                name="write replay",
                catch_response=True,
            ) as again:
                if again.status_code != 200 or again.json()["id"] != made.json()["id"]:
                    again.failure(f"replay answered {again.status_code}")

    @task(5)
    def read_list(self) -> None:
        self.call("GET", "/v1/tasks?limit=20&order=-number", 200, name="read list")

    @task(5)
    def read_one(self) -> None:
        if self.mine:
            path = f"/v1/tasks/{random.choice(self.mine)}"
            self.call("GET", path, 200, name="read one")

    @task(2)
    def change(self) -> None:
        if self.mine:
            self.call(
                "PATCH",
                f"/v1/tasks/{random.choice(self.mine)}",
                200,
                json={"priority": random.randint(1, 5)},
                name="write change",
            )

    @task(1)
    def complete(self) -> None:
        if len(self.mine) < 2:
            return
        task_id = self.mine.pop(random.randrange(len(self.mine)))
        path = f"/v1/tasks/{task_id}/complete"
        done = self.call("POST", path, 200, name="write complete")
        if done.status_code != 200:
            return
        told["completed"] += 1
        with self.client.get(
            f"/v1/tasks/{task_id}", name="read completed", catch_response=True
        ) as read:
            if read.status_code != 200 or read.json()["status"] != "done":
                read.failure(
                    f"completed task reads back {read.status_code} {read.text}"
                )


@events.quitting.add_listener
def write_tally(**_: object) -> None:
    with open(os.environ["LOAD_TALLY"], "w") as handle:
        json.dump(told, handle)

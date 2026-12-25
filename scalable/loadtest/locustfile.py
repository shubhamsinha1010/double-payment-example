"""100k buyers chasing 80k seats of one show.

    pip install locust
    locust -f loadtest/locustfile.py --host http://localhost:8000 -u 20000 -r 2000
"""

import random

from locust import FastHttpUser, between, task

SHOW_ID = 1
SEATS = [f"S{section}-{n}" for section in range(200) for n in range(400)]


class Buyer(FastHttpUser):
    wait_time = between(0.05, 0.2)

    def on_start(self) -> None:
        self.headers = {"X-User-Id": str(random.randint(1, 10**12))}

    @task
    def hold_and_pay(self) -> None:
        seat = random.choice(SEATS)
        with self.client.post(
            "/holds",
            json={"show_id": SHOW_ID, "seat": seat},
            headers=self.headers,
            name="POST /holds",
            catch_response=True,
        ) as response:
            if response.status_code in (409, 429):
                response.success()
                return
            if response.status_code != 201:
                return
            hold_id = response.json()["hold_id"]

        self.client.post(f"/holds/{hold_id}/payment", headers=self.headers, name="POST /payment")

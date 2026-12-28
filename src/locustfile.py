import os
from locust import HttpUser, between, task


class UpscAiUser(HttpUser):
    host = os.getenv("UPSC_AI_HOST", "https://upsc-ai-backend-9vnt.onrender.com")
    wait_time = between(1.5, 4.0)
    weight = 1

    @task(4)
    def chapters(self):
        with self.client.get(
            "/api/laxmikanth/chapters",
            name="[upsc_ai] /api/laxmikanth/chapters",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(3)
    def latest_notes(self):
        with self.client.get(
            "/api/notes/latest",
            name="[upsc_ai] /api/notes/latest",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(2)
    def ca_feed(self):
        with self.client.get(
            "/api/current-affairs/feed?limit_per_bucket=5",
            name="[upsc_ai] /api/current-affairs/feed",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(1)
    def health(self):
        with self.client.get(
            "/health",
            name="[upsc_ai] /health",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")


class NewspaperAiUser(HttpUser):
    host = os.getenv("NEWSPAPER_AI_HOST", "https://newspaper-upsc-ai.onrender.com")
    wait_time = between(1.5, 4.0)
    weight = 1

    @task(3)
    def daily_press_notes(self):
        with self.client.get(
            "/api/v1/daily-press/notes",
            name="[newspaper_ai] /api/v1/daily-press/notes",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(3)
    def issues_updated_today(self):
        with self.client.get(
            "/api/issues/updated-today?limit=10",
            name="[newspaper_ai] /api/issues/updated-today",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(2)
    def pyq_chapters(self):
        with self.client.get(
            "/api/v1/pyqs/chapters",
            name="[newspaper_ai] /api/v1/pyqs/chapters",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(2)
    def daily_challenge_today(self):
        with self.client.get(
            "/api/v1/daily-challenge/today",
            name="[newspaper_ai] /api/v1/daily-challenge/today",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")

    @task(1)
    def health(self):
        with self.client.get(
            "/health",
            name="[newspaper_ai] /health",
            catch_response=True,
        ) as r:
            if r.status_code != 200:
                r.failure(f"status {r.status_code}")
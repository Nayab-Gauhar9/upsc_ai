import io
import json
import re
import time
from datetime import datetime, timezone
from typing import Optional

from src.celery.llm_rotator import execute_with_key_failover
from src.analyser.study_llm import UPSCStudySynthesizer
from src.storage.minio_client import MinIOStorage
from src.classifiers.taxonomy import CHAPTER_BY_TITLE, is_valid_chapter, get_chapter_title

SYNTHESIS_MODELS = [
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-31b-it:free",
    "openrouter/free",
]


def _strip_markdown_bold(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).replace("**", "")


def _sanitize_study_payload(study_result, generated_at: str) -> dict:
    """Convert study_result (Pydantic model or dict) to clean JSON dict with current generated_at."""
    if hasattr(study_result, "model_dump"):
        data = study_result.model_dump(mode="json")
    elif hasattr(study_result, "dict"):
        data = study_result.dict()
    elif isinstance(study_result, dict):
        data = dict(study_result)
    else:
        data = dict(vars(study_result))

    data["generated_at"] = generated_at

    def _clean_value(val):
        if isinstance(val, str):
            return _strip_markdown_bold(val)
        if isinstance(val, list):
            return [_clean_value(item) for item in val]
        if isinstance(val, dict):
            return {k: _clean_value(v) for k, v in val.items()}
        return val

    return _clean_value(data)


class StudySynthesisPipeline:
    """Pipeline to synthesize in-depth UPSC study intelligence and persist to R2."""

    def __init__(self):
        self.storage = MinIOStorage()
        self.synthesizer = UPSCStudySynthesizer()

    def _normalize_chapter(self, raw_chapter: str) -> str:
        """Ensures the chapter strictly maps to canonical taxonomy.py titles."""
        clean = raw_chapter.strip()
        if clean in CHAPTER_BY_TITLE:
            return clean

        try:
            tokens = clean.replace("-", " ").replace("_", " ").split()
            for token in tokens:
                token_clean = token.replace("Chapter", "").replace("ch", "").strip()
                if token_clean.isdigit():
                    ch_num = int(token_clean)
                    if is_valid_chapter(ch_num):
                        return get_chapter_title(ch_num)
        except Exception:
            pass

        return clean

    def _invoke_synthesizer(self, chapter_name, topic, record, api_key=None, model_name=None):
        """Helper to invoke synthesis via round-robin key and model fallback."""
        return self.synthesizer.synthesize(
            chapter_name=chapter_name,
            topic=topic,
            record=record,
            api_key=api_key,
            model_name=model_name,
        )

    def _persist_smart_notes(
        self,
        chapter_name: str,
        topic: str,
        prid: str,
        notes_object_name: str,
        study_result,
    ) -> str:
        """Persist smart notes with an authoritative current UTC generated_at timestamp."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        if hasattr(study_result, "generated_at"):
            try:
                setattr(study_result, "generated_at", now_dt)
            except Exception:
                pass

        sanitized = _sanitize_study_payload(study_result, now_iso)

        if hasattr(self.storage, "upload_json"):
            self.storage.upload_json(notes_object_name, sanitized)
            return notes_object_name

        raw_bytes = json.dumps(sanitized, indent=2, ensure_ascii=False).encode("utf-8")
        bucket = getattr(self.storage, "bucket", None) or getattr(self.storage, "bucket_name", None)
        client = getattr(self.storage, "client", None) or getattr(self.storage, "s3", None)
        if client is not None and bucket:
            client.put_object(
                bucket,
                notes_object_name,
                io.BytesIO(raw_bytes),
                length=len(raw_bytes),
                content_type="application/json",
            )
            return notes_object_name

        return self.storage.upload_smart_notes(
            chapter_name=chapter_name,
            topic=topic,
            prid=prid,
            study_intelligence=study_result,
        )

    def process_all_relevant(
        self,
        limit: Optional[int] = None,
        delay_between_calls: float = 30.0,
    ):
        """
        Scans 'pib/classified/' folders, generates deep UPSC smart notes,
        and saves them to R2.
        """
        processed = 0
        synthesized = 0
        skipped = 0

        objects = list(self.storage.list_objects("pib/classified/"))
        print(f"\n[PIPELINE] Found {len(objects)} total objects under 'pib/classified/' tree.")

        for obj in objects:
            object_name = obj.object_name

            if object_name.endswith("/") or "smart_notes_" in object_name:
                continue

            if limit is not None and synthesized >= limit:
                print(f"\n[LIMIT REACHED] Stopped after synthesizing {limit} articles.")
                break

            processed += 1
            parts = object_name.split("/")
            if len(parts) < 4:
                continue

            raw_chapter = parts[2]
            topic = parts[3]
            prid_file = parts[4]
            prid = prid_file.replace(".json", "")

            chapter_name = self._normalize_chapter(raw_chapter)

            notes_object_name = f"pib/smart_notes/{chapter_name}/{topic}/smart_notes_{prid}.json"

            if self.storage.object_exists(notes_object_name):
                print(f"[SKIP] Smart notes already exist for PRID: {prid}")
                skipped += 1
                continue

            print(f"\n==================================================")
            print(f" [SYNTHESIS START] PRID: {prid}")
            print(f" Chapter: {chapter_name} (Source: {raw_chapter}) | Topic: {topic}")
            print(f" Source: {object_name}")
            print(f"==================================================")

            try:
                payload = self.storage.get_json(object_name)
                record = payload.get("record", {}) or payload

                content = (
                    record.get("article_text")
                    or record.get("content")
                    or record.get("body")
                    or record.get("summary")
                    or payload.get("text", "")
                )
                title = record.get("title") or record.get("headline") or payload.get("title", "")

                prepared_record = {
                    "title": title,
                    "article_text": content,
                }

                print(" -> Running LLM study intelligence synthesis via OpenRouter (round-robin)...")
                study_result = execute_with_key_failover(
                    self._invoke_synthesizer,
                    chapter_name,
                    topic,
                    prepared_record,
                    models=SYNTHESIS_MODELS,
                )

                saved_path = self._persist_smart_notes(
                    chapter_name=chapter_name,
                    topic=topic,
                    prid=prid,
                    notes_object_name=notes_object_name,
                    study_result=study_result,
                )
                synthesized += 1
                print(f" -> [STORAGE SUCCESS] Uploaded to: '{saved_path}'")

                print(f"    Headline      : {study_result.headline}")
                print(f"    Backward Links: {len(study_result.backward_linkages)} linkages")
                print(f"    Prelims Points: {len(study_result.prelims_practice_points)} items")

                print(f" -> Pausing for {delay_between_calls}s before next article...")
                time.sleep(delay_between_calls)

            except Exception as e:
                print(f"[ERROR] Failed synthesizing study intelligence for PRID {prid}: {e}")

        print(f"\n==================================================")
        print(f" STUDY SYNTHESIS PIPELINE SUMMARY")
        print(f" Total Checked               : {processed}")
        print(f" Skipped (Already Generated) : {skipped}")
        print(f" Newly Synthesized           : {synthesized}")
        print(f"==================================================")

        return {
            "processed": processed,
            "skipped": skipped,
            "synthesized": synthesized,
        }


if __name__ == "__main__":
    pipeline = StudySynthesisPipeline()
    pipeline.process_all_relevant()
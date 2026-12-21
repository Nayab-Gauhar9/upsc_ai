# src/pipelines/analyser_3_nvidia.py
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

from src.analyser.study_llm import SYSTEM_PROMPT, UPSCStudySynthesizer
from src.analyser.study_schema import StudyIntelligenceResult
from src.classifiers.taxonomy import CHAPTER_BY_TITLE, get_chapter_title, is_valid_chapter
from src.storage.minio_client import MinIOStorage

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_PATH = _REPO_ROOT / ".env"
if _ENV_PATH.exists():
    load_dotenv(dotenv_path=_ENV_PATH, override=True)
else:
    load_dotenv(override=True)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"

NVIDIA_SYNTHESIS_MODELS = [
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
]


def _sanitize_key(raw: str) -> str:
    cleaned = raw.replace("\ufeff", "").replace("\r", "").replace("\n", "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def _load_nvidia_keys() -> List[str]:
    raw_pool = os.getenv("NVIDIA_API_KEYS") or os.getenv("NVIDIA_API_KEY") or ""
    keys: List[str] = []
    for part in raw_pool.split(","):
        key = _sanitize_key(part)
        if key and key not in keys:
            keys.append(key)
    return keys


def _strip_markdown_bold(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).replace("**", "")


def _sanitize_study_payload(study_result: Any, generated_at: str) -> dict:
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

    def _clean_value(val: Any) -> Any:
        if isinstance(val, str):
            return _strip_markdown_bold(val)
        if isinstance(val, list):
            return [_clean_value(item) for item in val]
        if isinstance(val, dict):
            return {k: _clean_value(v) for k, v in val.items()}
        return val

    return _clean_value(data)


class NvidiaUPSCStudySynthesizer(UPSCStudySynthesizer):
    """UPSCStudySynthesizer wired directly to NVIDIA NIM with explicit Bearer auth."""

    def __init__(
        self,
        keys: List[str],
        model_name: str = NVIDIA_SYNTHESIS_MODELS[0],
        temperature: float = 0.15,
    ):
        if not keys:
            raise ValueError("NVIDIA_API_KEY or NVIDIA_API_KEYS is not set.")
        self.nvidia_keys = keys
        # Satisfy parent check without requiring OPENROUTER_API_KEY
        os.environ.setdefault("OPENROUTER_API_KEY", keys[0])
        super().__init__(
            model_name=model_name,
            temperature=temperature,
            api_key=keys[0],
        )

    def _build_llm(self, key: str, model: str) -> ChatOpenAI:
        clean_key = _sanitize_key(key)
        clean_model = model.removesuffix(":free")
        return ChatOpenAI(
            model=clean_model,
            api_key=clean_key,
            base_url=NVIDIA_BASE_URL,
            temperature=self.temperature,
            max_tokens=12288,
            default_headers={"Authorization": f"Bearer {clean_key}"},
        )

    def synthesize(
        self,
        chapter_name: str,
        topic: str,
        record: Dict[str, Any],
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> StudyIntelligenceResult:
        article_text = (
            record.get("article_text")
            or record.get("content")
            or record.get("body")
            or record.get("summary")
            or ""
        )
        title = record.get("title") or record.get("headline") or ""

        clean_chapter = chapter_name.strip()
        if clean_chapter in CHAPTER_BY_TITLE:
            validated_chapter = clean_chapter
        else:
            try:
                ch_num = int(clean_chapter.split()[0].replace("Chapter", "").strip())
                validated_chapter = (
                    get_chapter_title(ch_num) if is_valid_chapter(ch_num) else clean_chapter
                )
            except Exception:
                validated_chapter = clean_chapter

        active_key = _sanitize_key(api_key or self.nvidia_keys[0])
        active_model = (model_name or self.model_name).removesuffix(":free")
        active_llm = self._build_llm(active_key, active_model)
        active_chain = self.prompt | active_llm.with_structured_output(StudyIntelligenceResult)

        return active_chain.invoke(
            {
                "chapter_name": validated_chapter,
                "topic": topic,
                "title": title,
                "article_text": article_text[:4500],
            }
        )


class StudySynthesisPipeline:
    """Pipeline to synthesize in-depth UPSC study intelligence and persist to R2."""

    def __init__(self, models: Optional[List[str]] = None):
        self.storage = MinIOStorage()
        self.keys = _load_nvidia_keys()
        if not self.keys:
            raise RuntimeError(
                f"No valid NVIDIA_API_KEY / NVIDIA_API_KEYS found (checked {_ENV_PATH})."
            )
        self.models = models or list(NVIDIA_SYNTHESIS_MODELS)
        self.key_index = 0
        self.synthesizer = NvidiaUPSCStudySynthesizer(
            keys=self.keys,
            model_name=self.models[0],
        )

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
        """Helper to invoke synthesis via NVIDIA round-robin key and model fallback."""
        return self.synthesizer.synthesize(
            chapter_name=chapter_name,
            topic=topic,
            record=record,
            api_key=api_key,
            model_name=model_name,
        )

    def _execute_with_nvidia_failover(
        self,
        chapter_name: str,
        topic: str,
        prepared_record: Dict[str, Any],
        models: List[str],
    ) -> StudyIntelligenceResult:
        last_error: Optional[Exception] = None
        for model_name in models:
            for _ in range(len(self.keys)):
                key = self.keys[self.key_index % len(self.keys)]
                self.key_index += 1
                try:
                    return self._invoke_synthesizer(
                        chapter_name=chapter_name,
                        topic=topic,
                        record=prepared_record,
                        api_key=key,
                        model_name=model_name,
                    )
                except Exception as exc:
                    last_error = exc
        assert last_error is not None
        raise last_error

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
            if len(parts) < 5:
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

                print(" -> Running LLM study intelligence synthesis via NVIDIA NIM (round-robin)...")
                study_result = self._execute_with_nvidia_failover(
                    chapter_name=chapter_name,
                    topic=topic,
                    prepared_record=prepared_record,
                    models=self.models,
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
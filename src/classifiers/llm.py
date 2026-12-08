import os
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from src.classifiers.base import ArticleClassifier
from src.classifiers.schema import ClassificationResult
from src.classifiers.prompts import SYSTEM_PROMPT
from src.classifiers.taxonomy import LAXMIKANTH_8TH_EDITION

load_dotenv()

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_CLASSIFIER_MODEL = os.getenv(
    "OPENROUTER_CLASSIFIER_MODEL",
    "nvidia/nemotron-3.5-lightning:free",
)


def _default_headers() -> Dict[str, str]:
    headers: Dict[str, str] = {"X-Title": "Polity Mentor"}
    referer = os.getenv("OPENROUTER_SITE_URL") or os.getenv("APP_URL")
    if referer:
        headers["HTTP-Referer"] = referer
    return headers


class LangChainOpenRouterClassifier(ArticleClassifier):
    PROVIDER = "openrouter"
    MODEL = DEFAULT_CLASSIFIER_MODEL
    MAX_TOKENS = 5000

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: str = DEFAULT_CLASSIFIER_MODEL,
        temperature: float = 0.1,
    ):
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY")
        if not self.api_key:
            raise ValueError(
                "OPENROUTER_API_KEY is not set. Please set OPENROUTER_API_KEY or pass api_key."
            )

        self.MODEL = model_name or DEFAULT_CLASSIFIER_MODEL
        self.temperature = temperature

        self.llm = self._build_llm(self.api_key, self.MODEL)
        self.structured_llm = self.llm.with_structured_output(ClassificationResult)

        self.prompt = ChatPromptTemplate.from_messages([
            ("system", SYSTEM_PROMPT),
            (
                "human",
                (
                    "Classify the following PIB article for Indian Polity relevance.\n\n"
                    "Use exactly one Laxmikanth chapter when the article is relevant.\n"
                    "If it is not relevant, set chapter_number, topic, and subtopic to null.\n\n"
                    "Keep the reason concise, no more than 25 words.\n"
                    "Return only the requested JSON object.\n\n"
                    "Laxmikanth chapters:\n{chapters}\n\n"
                    "Article title:\n{title}\n\n"
                    "Article text:\n{article_text}"
                ),
            ),
        ])

        self.chain = self.prompt | self.structured_llm

    def _build_llm(self, key: str, model: str) -> ChatOpenAI:
        return ChatOpenAI(
            model=model,
            api_key=key,
            base_url=OPENROUTER_BASE_URL,
            temperature=self.temperature,
            max_tokens=self.MAX_TOKENS,
            default_headers=_default_headers(),
        )

    @staticmethod
    def _chapter_text() -> str:
        return "\n".join(
            f"{number}. {name}"
            for number, name in LAXMIKANTH_8TH_EDITION.items()
        )

    def classify(
        self,
        record: Dict[str, Any],
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> ClassificationResult:
        chapters = self._chapter_text()
        title = record.get("title", "")
        article_text = record.get("article_text", "") or record.get("content", "")

        active_key = api_key or self.api_key
        active_model = model_name or self.MODEL
        if active_model:
            self.MODEL = active_model

        if active_key != self.api_key or active_model != self.llm.model_name:
            active_llm = self._build_llm(active_key, active_model)
            active_chain = self.prompt | active_llm.with_structured_output(ClassificationResult)
        else:
            active_chain = self.chain

        result: ClassificationResult = active_chain.invoke({
            "chapters": chapters,
            "title": title,
            "article_text": article_text,
        })

        if result.classified_at is None:
            result.classified_at = datetime.now(timezone.utc)

        return result

    def classify_batch(
        self, items: List[Dict[str, Any]], max_concurrency: int = 2
    ) -> List[ClassificationResult]:
        """Classify multiple article records in batch mode."""
        formatted_items = [
            {
                "chapters": self._chapter_text(),
                "title": item.get("title", ""),
                "article_text": item.get("article_text", "") or item.get("content", ""),
            }
            for item in items
        ]
        return self.chain.batch(formatted_items, config={"max_concurrency": max_concurrency})
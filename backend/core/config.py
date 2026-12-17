import os
from pathlib import Path

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env")

llm = ChatOpenAI(
    model=os.environ["OPENAI_MODEL"],
    api_key=os.environ["OPENAI_API_KEY"],
    base_url=os.getenv("OPENAI_BASE_URL") or None,
    temperature=0,
    streaming=True,
)


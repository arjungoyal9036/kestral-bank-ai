import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PROMPTS_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "..", "prompts"))
if not os.path.isdir(os.environ["PROMPTS_DIR"]):
    os.environ["PROMPTS_DIR"] = "/app/prompts"

"""Versioned prompt templates loaded from the prompts/ folder (prompts/<template>/v<N>.yaml).

Templates are assets, not code: each file carries id, version, purpose, default model parameters,
a system prompt, optional few-shot examples and a user template with {{placeholders}}.
"""
import os
from dataclasses import dataclass
from functools import lru_cache

import yaml

import config


class PromptError(Exception):
    pass


@dataclass(frozen=True)
class PromptTemplate:
    id: str
    version: str
    description: str
    system: str
    user_template: str
    few_shot: tuple
    params: dict

    @property
    def ref(self) -> str:
        return f"{self.id}@v{self.version}"

    def render_user(self, **values) -> str:
        text = self.user_template
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", str(value))
        return text

    def messages(self, **values) -> list[dict]:
        msgs = [{"role": "system", "content": self.system.strip()}]
        for example in self.few_shot:
            msgs.append({"role": "user", "content": example["user"].strip()})
            msgs.append({"role": "assistant", "content": example["assistant"].strip()})
        msgs.append({"role": "user", "content": self.render_user(**values).strip()})
        return msgs


@lru_cache(maxsize=64)
def load(template_id: str, version: str) -> PromptTemplate:
    version = str(version).lstrip("v")
    path = os.path.join(config.PROMPTS_DIR, template_id, f"v{version}.yaml")
    if not os.path.exists(path):
        raise PromptError(f"Prompt template {template_id} v{version} not found at {path}")
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if str(data.get("version")) != version or data.get("id") != template_id:
        raise PromptError(f"{path}: id/version inside the file do not match its location")
    for required in ("system", "user_template"):
        if not data.get(required):
            raise PromptError(f"{path}: missing '{required}'")
    return PromptTemplate(id=template_id, version=version, description=data.get("description", ""),
                          system=data["system"], user_template=data["user_template"],
                          few_shot=tuple(data.get("few_shot") or ()), params=data.get("parameters") or {})


def available() -> dict:
    out = {}
    if os.path.isdir(config.PROMPTS_DIR):
        for template_id in sorted(os.listdir(config.PROMPTS_DIR)):
            folder = os.path.join(config.PROMPTS_DIR, template_id)
            if os.path.isdir(folder):
                out[template_id] = sorted(f[1:-5] for f in os.listdir(folder) if f.startswith("v") and f.endswith(".yaml"))
    return out

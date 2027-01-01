"""Patterns for the Markdown the models write."""

import re

YAML_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL)

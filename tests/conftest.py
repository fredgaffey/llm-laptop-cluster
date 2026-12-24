import os

# The CLI checks wombat for newer Claude skills (lb/skills.py): never from tests.
os.environ.setdefault("LB_NO_SKILL_CHECK", "1")

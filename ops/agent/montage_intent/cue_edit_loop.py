"""Legacy import for omni_story.app.application.agents.dialogue_editor."""
import sys
from omni_story.app.application.agents import dialogue_editor as implementation
sys.modules[__name__] = implementation

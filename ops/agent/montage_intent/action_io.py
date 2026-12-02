"""Legacy import for omni_story.app.application.tools.actions."""
import sys
from omni_story.app.application.tools import actions as implementation
sys.modules[__name__] = implementation

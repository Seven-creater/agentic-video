"""Legacy import for omni_story.app.application.tools.preview."""
import sys
from omni_story.app.application.tools import preview as implementation
sys.modules[__name__] = implementation

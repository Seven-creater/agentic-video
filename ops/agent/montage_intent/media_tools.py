"""Legacy import for omni_story.app.infrastructure.media."""
import sys
from omni_story.app.infrastructure import media as implementation
sys.modules[__name__] = implementation

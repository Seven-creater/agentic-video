"""Legacy import for omni_story.app.infrastructure.request_budget."""
import sys
from omni_story.app.infrastructure import request_budget as implementation
sys.modules[__name__] = implementation

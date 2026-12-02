"""Legacy import for omni_story.app.infrastructure.audio_clock."""
if __name__ == '__main__':
    import runpy
    runpy.run_module('omni_story.app.infrastructure.audio_clock', run_name='__main__')
else:
    import sys
    from omni_story.app.infrastructure import audio_clock as implementation
    sys.modules[__name__] = implementation

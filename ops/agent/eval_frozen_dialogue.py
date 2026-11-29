"""Run one frozen-dialogue condition with its matching tool contract."""
import argparse
from pathlib import Path

import frozen_menu_v1
import range_editor_v2
from omni_story.agent.recorded_edit import read


def run(data, folder, group, server, steps=7):
    if frozen_menu_v1.CONFIGS[group][1]:
        return range_editor_v2.run(data, folder, group, server, steps)
    return frozen_menu_v1.select(data, folder, group, server)


# Original callers import this entry point directly.
select = run


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', type=Path)
    parser.add_argument('folder', type=Path)
    parser.add_argument('group', choices=frozen_menu_v1.CONFIGS)
    parser.add_argument('--server', type=Path, required=True)
    args = parser.parse_args()
    run(read(args.case), args.folder, args.group, args.server)

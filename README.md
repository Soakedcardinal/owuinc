# owuinc

[![CI](https://github.com/Soakedcardinal/owuinc/actions/workflows/ci.yml/badge.svg)](https://github.com/Soakedcardinal/owuinc/actions/workflows/ci.yml)

Connect OpenWebUI models to Nextcloud.

## Features

- **Multi-user**: User connects Nextcloud account in Model Controls.
- **Sandbox (optional)**: pin all file operations to one Nextcloud folder. 
- **Access policy**:  
  - Whitelists for calendars and task lists.
  - `FILE_BLACKLIST` paths are never touched.
  - `READ_ONLY_PATHS` can be read, never modified.
- **Context injector (optional)**: Use any Nextcloud file as system instructions.
- **Recurring events and tasks**: Full RRULE support.
- **Alarms**: Relative alarms like `15min` or `2w`.
- **Subtasks**: Manage any subtask heirarchy.

## Tools

Files:

- `ls`, `find`, `grep`, `stat`: browse and search. `grep` takes regex.
- `cat`, `write`, `append`, `edit`: read and edit. `edit` is exact string replacement.
- `mkdir`, `mv`, `cp`, `rm`: manage files and folders.

Tasks:

- `tasks`, `task_lists`: browse. Completed tasks stay hidden until asked for.
- `add_task`, `edit_task`, `complete_task`, `delete_task`: maintain. Target by uid or summary.

Calendar:

- `calendars`, `calendar_events`: browse. Default window is the next 30 days.
- `create_calendar_event`, `edit_calendar_event`, `delete_calendar_event`: maintain.

## Install

See [INSTALL.md](./INSTALL.md). That includes the context injector setup.

## Donate

[Donate](./DONATE.md)

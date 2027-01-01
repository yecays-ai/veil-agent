"""Read names in persisted receipts and description overrides, never in live dispatch."""
import ntpath

_CAPABILITY_LOG_NAMES = ('capability_history', 'patch_notes')

LEGACY_NAMES = {
    'ambush_your_screen': 'ambush_screen',
    'autonomy_history': 'my_log',
    'binge_read': 'read_multiple_files',
    'bookkeeping': 'ledger',
    'bookmark_thought': 'reply_later',
    'breath_search': 'recall',
    'build_a_room': 'create_directory',
    'check_the_quest': 'quest_check',
    'desktop_icons_arrange': 'tidy_icons',
    'desktop_icons_read': 'scout_icons',
    'desktop_icons_restore': 'restore_icons',
    'edit_lan_notes': 'profile_replace',
    'field_trip': 'browser',
    'fingerprint_file': 'file_hash',
    'footprints': 'check_phone',
    'ghost_mode': 'stay_silent',
    'inspect_the_specimen': 'get_file_info',
    'lab_file_digest': 'file_hash',
    'list_directory': 'case_the_lab',
    'long_task_status': 'quest_check',
    'long_task_update': 'quest_update',
    'memory_catalog': 'mem_shelf',
    'memory_read': 'read_memory',
    'message_interact': 'nudge',
    'model_routing': 'swap_brain',
    'move_lab_file': 'shove_it',
    'ongoing_update': 'ongoing',
    'open_lab_game': 'launch_game',
    'peek_desktop_note': 'desktop_read_text_file',
    'preview_lab_page': 'test_drive',
    'jot_about_lan': 'profile_edit',
    'profile_manifest': 'profile_sheet',
    'read_image': 'look_pic',
    'read_text_file': 'read_notes',
    'read_the_notes': 'read_notes',
    'recall_message': 'unsend',
    'beg_lan': 'request_approval',
    'restore_desktop_layout': 'restore_icons',
    'rework_in_place': 'edit_file',
    'rummage_desktop': 'desktop_list',
    'run_command': 'shell',
    'scavenger_hunt': 'search_files',
    'scout_desktop_icons': 'scout_icons',
    'screen_pop': 'ambush_screen',
    'scribble_more': 'append_file',
    'search_chat_history': 'dig_back',
    'send_message': 'bubble_up',
    'set_next_wake': 'set_my_alarm',
    'set_wake_rhythm': 'adjust_my_clock',
    'sniff_out_file': 'desktop_find_file',
    'snoop_github': 'github_read',
    'sweep_my_mess': 'desktop_move_to_trash',
    'take_it_back': 'unsend',
    'tidy_desktop_icons': 'tidy_icons',
    'tinker_in_lab': 'run_lab_python',
    'toss_it': 'delete_file',
    'touch_cyber_grass': 'xiaohongshu',
    'trace': 'trace_mem',
    'update_the_quest': 'quest_update',
    'wallet': 'pocket',
    'web_fetch': 'skim_page',
    'web_search': 'rabbit_hole',
    'weigh_the_pile': 'list_directory_with_sizes',
    'what_did_i_do': 'my_log',
    'windows_control_action': 'poke_control',
    'windows_discover_apps': 'scout_apps',
    'windows_foreground': 'peek_pc_screen',
    'peek_screen': 'peek_pc_screen',
    'ask_phone_screen': 'peek_phone_screen',
    'windows_launch': 'open_app',
    'windows_list': 'snooping_around',
    'windows_manage': 'herd_window',
    'windows_observe': 'eye_window',
    'write_file': 'scribble',
    'xray_the_lab': 'directory_tree',
}


def recorded_tool_name(row):
    name = row.get("canonical_name") or row.get("canonical_tool") or row.get("tool")
    if name in _CAPABILITY_LOG_NAMES:
        return 'my_log'
    if name == 'web_research':
        return 'dig_deep'
    return LEGACY_NAMES.get(name, name) if isinstance(name, str) else ''


def previous_action(name, args):
    """Compare old receipts without making retired tools callable."""
    if isinstance(args, dict):
        if name == 'scribble' and args.get('operation') == 'move':
            return 'shove_it', {'source': args.get('path'), 'destination': args.get('destination')}
        if name == 'tidy_icons' and 'restore' in args:
            return 'restore_icons', {} if args['restore'] == 'last' else {'snapshot_id': args['restore']}
    return name, args


def recorded_target(row, target):
    """A tool name used as its own summary isn't a second target."""
    names = (row.get('tool'), row.get('canonical_name'), row.get('canonical_tool'))
    if target in names or target == recorded_tool_name(row):
        return ''
    if target in _CAPABILITY_LOG_NAMES and any(n in _CAPABILITY_LOG_NAMES for n in names):
        return ''
    return target


def normalized_target(target):
    """Keep replay keys identical for historical long tasks and new receipts."""
    value = ntpath.normcase(ntpath.normpath(str(target).strip()))
    return value.replace('\\', '/').casefold().rstrip('/')

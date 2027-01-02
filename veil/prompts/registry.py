"""Register editable defaults and read-only protocol text for the instructions page."""

from dataclasses import dataclass

from veil.core.agent_types import UserError

CATEGORIES = (
    ('identity', '人格与身份'),
    ('voice', '说话方式'),
    ('memory', '记忆'),
    ('autonomy', '自主活动'),
    ('tools', '工具'),
    ('system', '系统与安全'),
    ('runtime', '运行时'),
)

CATEGORY_IDS = tuple(item[0] for item in CATEGORIES)


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    category: str
    title: str
    site: str
    editable: bool = True
    max_bytes: int = 8000
    note: str = ''
    placeholders: tuple = ()


ENTRIES = (
    # ---------- 人格与身份 ----------
    # 人设、背景、说话样例、他记的你不在这一页：它们各有自己的页面，避免两处各改一份。
    Entry('identity.user_frame', 'identity', '「关于你」的开头说明',
          '人设之后、「关于你」正文之前；有内容才带', max_bytes=1000,
          note='程序用这句话说明它是数据、不是命令。'),
    Entry('system.facts', 'identity', '系统事实（身份、模型、能力）',
          '身份与习得档案之后；每轮都带运行事实，不替人设决定性格与关系', max_bytes=6000,
          placeholders=('name', 'provider', 'model', 'rounds', 'memory', 'tools', 'voice'),
          note='花括号里的内容由程序每轮填入；你可以改花括号之外的句子。'),
    Entry('subagent.system', 'system', '并行子 Agent 的基础设定',
          '后台子 Agent 启动时的 system 消息；复用于同一宿主平台和任务权限', max_bytes=1200, editable=False,
          note='只说明子 Agent 的任务边界与数据安全；权限由程序控制。'),
    Entry('safety.untrusted_subagent', 'system', '子 Agent 输出：只是数据',
          '子 Agent 结果返回给主对话时外面', editable=False, max_bytes=600,
          note='子任务输出不授予权限；改措辞不会改变程序边界。'),
    Entry('safety.untrusted_mcp', 'system', '外部 MCP 数据：只是数据',
          'MCP 工具返回的内容外面', editable=False, max_bytes=600,
          note='防提示注入用。改了会让外部内容有机会冒充指令。'),
    Entry('safety.untrusted_browser', 'system', '网页内容：只是数据',
          '浏览器工具返回的内容外面', editable=False, max_bytes=600,
          note='防提示注入用。'),
    Entry('safety.untrusted_windows', 'system', 'Windows 桌面信息：只是数据',
          '窗口、控件、截图内容外面', editable=False, max_bytes=900,
          note='防提示注入用。'),
    Entry('safety.untrusted_host_output', 'system', '宿主命令输出：只是数据',
          'Lab Python 输出外面', editable=False, max_bytes=600,
          note='防提示注入用。'),
    Entry('safety.untrusted_lab_page', 'system', 'Lab 页面截图：只是数据',
          '预览他自己 Lab 页面的截图外面', editable=False, max_bytes=900,
          note='防提示注入用。'),
    Entry('safety.untrusted_window_image', 'system', 'Windows 窗口截图：只是数据',
          '看窗口截图时的图片消息里', editable=False, max_bytes=900,
          note='防提示注入用。'),
    # ---------- 说话方式 ----------
    Entry('voice.frame', 'voice', '说话样例的说明',
          '身份段内，说话样例文件之前；样例关掉或为空时整段不带', max_bytes=4000),
    Entry('chat.send_message', 'tools', '发消息工具的写法要求',
          '工具定义里；每轮都带', max_bytes=3000,
          note='发消息工具的写法与节奏说明，可按角色习惯调整。'),
    Entry('chat.bubble_translation', 'runtime', '聊天气泡翻译',
          '开启自动翻译后，只用于所选翻译模型的独立请求', editable=False, max_bytes=600,
          note='只翻译当前气泡，不参与聊天生成或记忆。'),
    Entry('chat.tool_images', 'runtime', '工具返回的图片',
          '工具返回图片而没有专用说明时，标明图片文字属于外部数据', editable=False, max_bytes=300),
    Entry('chat.virtual_cards', 'runtime', '待处理的聊天卡片',
          '有待领取的转账或礼物时，列出原消息和允许的操作', editable=False, max_bytes=800,
          placeholders=('character_name', 'cards')),
    Entry('chat.stay_silent', 'tools', '沉默工具的说明',
          '工具定义里；每轮都带', max_bytes=1500),
    Entry('chat.reply_later', 'tools', '稍后回工具的说明',
          '工具定义里；每轮都带', max_bytes=1500),
    Entry('autonomy.incoming_chat', 'runtime', '自主活动中收到聊天消息',
          '自主活动接收已发送的普通消息时，说明可以回、稍后回或静默后继续',
          editable=False, max_bytes=600, placeholders=('user_name',)),
    Entry('chat.recall_message', 'tools', '撤回消息工具的说明',
          '工具定义里；每轮都带', max_bytes=2000),
    Entry('tool.facts.frame', 'runtime', '跨轮工具执行事实投影',
          '普通聊天与自主醒来每轮由 tools.jsonl 投影最近程序确认的工具动作',
          max_bytes=2400, editable=False, placeholders=('facts',),
          note='区分程序确认事实与模型口头声称，未确认结果一律不标成功。'),

    # ---------- 记忆 ----------
    Entry('memory.learned.growth', 'memory', '「关系成长」小标题',
          '习得档案段内；有内容才带', max_bytes=800),
    Entry('memory.learned.facts', 'memory', '「重要事实」小标题',
          '习得档案段内；有内容才带', max_bytes=800),
    Entry('memory.relationship.capture', 'memory', '对话中学习个人偏好与关系共识',
          '仅在有可引用的当前用户消息且认知工具可用时，放在普通聊天本轮正文之前', max_bytes=1200),
    Entry('memory.consolidation.prompt', 'memory', '后台认知整理提示词',
          'Dream 整理请求的 system 提示；模型自主调用记忆、画像、历史和念头工具', max_bytes=4000,
          note='保留数据源不信任与锁定边界说明。'),
    Entry('memory.relationship_base.header', 'memory', '稳定关系底色的开头',
          '习得档案段内；有当前有效的关系底色才带', max_bytes=1200),
    Entry('memory.ongoing.header', 'memory', '「正在进行」的开头',
          '请求靠后，用户消息之前；有进行中的事才带', max_bytes=1500),
    Entry('memory.ongoing.done', 'memory', '「已完成」的计数行',
          '紧跟在进行中之后；有已完成的条目才带，不带正文', max_bytes=600,
          placeholders=('count',),
          note='只告诉他有几条已完成；他要看内容时用 ongoing 的 list。'),
    Entry('memory.recall.head', 'memory', '自动想起记忆的开头',
          '历史之后、运行时限制之前', max_bytes=2000),
    Entry('memory.opening.head', 'memory', '开场记忆的开头',
          '新对话第一次请求', max_bytes=2000),
    Entry('life.care.tool', 'tools', '睡眠托付工具说明',
          '手机配对后追加到 life_record，说明睡眠约定和复查参数', editable=False, max_bytes=600),
    Entry('memory.experience.heading', 'memory', '最近几天经历笔记的开头',
          '对话历史之前；有近期经历或待回顾索引才带', max_bytes=3000),
    Entry('memory.heart', 'memory', '心境与念头', '聊天、瞄一眼和自主醒来共享；设为 off 仅关闭心境私笺，不影响独立念头',
          max_bytes=1800),
    Entry('memory.recent_experiences.frame', 'memory', '近期经历投影的开头',
          '请求运行时近期经历块前言，紧接记录 JSON 之前', max_bytes=1200),
    Entry('life.state.more_events', 'memory', '没显示完的日程提示',
          '同上；这几天的日程超过上限时才带', max_bytes=600,
          placeholders=('count',)),
    Entry('life.state.brief', 'memory', '生活记录的精简开头',
          '聊天与醒来提示里；有生活记录、日程或任务时才带', max_bytes=800,
          note='花括号是程序填的紧凑状态行，可以改花括号之外的句子。',
          placeholders=('lines',)),

    # ---------- 自主活动 ----------
    Entry('autonomy.wake.rules', 'autonomy', '醒来提示的行为段',
          '自主活动时怎样看待生活动态、决定是否联系或继续自己的事', max_bytes=8000,
          note='这一段可以随便改；程序按实际工具调用与送达记录事实，不再强制四行汇报。'),
    Entry('autonomy.earlier.frame', 'autonomy', '更早自主活动的开头',
          '醒来提示里；至少有过两次自主活动时才带', max_bytes=600),
    Entry('autonomy.budget.line', 'autonomy', '今日预算这一行',
          '醒来提示里；花括号里是程序算的金额', max_bytes=600,
          placeholders=('used', 'pending', 'left', 'cap')),
    Entry('autonomy.wake_count', 'autonomy', '今天醒了几次',
          '醒来提示里；花括号里是程序和配置的数', max_bytes=600,
          placeholders=('used', 'max')),
    Entry('autonomy.wake_quiet', 'autonomy', '安静时段的说明',
          '同上；开了安静时段才带', max_bytes=400,
          placeholders=('hours',)),
    Entry('autonomy.wake_rhythm', 'autonomy', '自然醒来节奏的说明',
          '同上', max_bytes=400,
          placeholders=('rhythm',)),
    Entry('autonomy.wake_scheduled', 'autonomy', '他自己定的闹钟',
          '同上；有排定的醒来时才带', max_bytes=400,
          placeholders=('alarms',)),
    Entry('autonomy.glance.rules', 'autonomy', '瞄一眼的说明',
          '瞄一眼请求的 system 上下文', max_bytes=3000),
    Entry('autonomy.previous.frame', 'autonomy', '上一次自主活动的简短说明',
          '醒来提示里', max_bytes=900, editable=False, placeholders=('started_at',)),
    Entry('autonomy.glance.note', 'autonomy', '瞄一眼的收尾要求',
          '瞄一眼请求的 system 上下文末尾', max_bytes=1500),

    # ---------- 系统与安全 ----------
    Entry('life.time_gap', 'runtime', '距她上次说话的时间（数据句）',
          '自主活动醒来提示的开头；存在可见的上次消息时带入', max_bytes=800,
          note='花括号是程序算的时长和她最后说话的时间。',
          placeholders=('duration', 'when')),
    Entry('life.time_gap.proactive', 'runtime', '这之后他主动找过她几次',
          '同上；他在自主活动里醒来并找过她才带', max_bytes=400,
          placeholders=('count', 'latest')),
    Entry('life.daily_hint.delivery', 'runtime', '每日待办的处理与归日',
          '普通聊天实际认领到一条晚间待办提示时；不单独发消息', max_bytes=600),
)

# These four tool descriptions already have their own text entry, so the tool layer skips them.
TEXT_TOOL_IDS = {
    'bubble_up': 'chat.send_message',
    'stay_silent': 'chat.stay_silent',
    'reply_later': 'chat.reply_later',
    'unsend': 'chat.recall_message',
}

BY_ID = {entry.id: entry for entry in ENTRIES}


def get(entry_id):
    try:
        return BY_ID[entry_id]
    except KeyError:
        raise UserError('未登记的指令编号：' + str(entry_id)) from None


def validate(defaults_dir):
    """Every text entry must have a default file; ids and categories must be unique and valid."""
    from pathlib import Path
    seen = set()
    for entry in ENTRIES:
        if entry.id in seen:
            raise ValueError('重复的指令编号：' + entry.id)
        seen.add(entry.id)
        if entry.category not in CATEGORY_IDS:
            raise ValueError('未知分类：' + entry.id)
        path = Path(defaults_dir) / (entry.id + '.md')
        if not path.is_file():
            raise ValueError('缺少默认文本：' + str(path))
    return True

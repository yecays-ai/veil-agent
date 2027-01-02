"""Shared lexical tokenization, independent of memory indexes and persona files."""
import re

WORD = re.compile(r'[\u4e00-\u9fffA-Za-z0-9_]')
CHINESE_STOPWORDS = frozenset("""
的 了 是 在 这 那 这个 那个 这些 那些 一个 一种 什么 怎么 怎样 为什么
吗 呢 啊 吧 呀 哦 嗯 哈 嘛 啦 就 都 也 还 又 很 太 更 最 有 会 能 可以 要 想 觉得 知道
已经 一直 还是 但是 因为 所以 如果 然后 而且 只是 就是 真的 有点 一些 事情 时候 感觉 自己 一样
""".split())
ENGLISH_STOPWORDS = frozenset("""
a an the and or but if as at by for from in into of on to with about after before
is am are was were be been being do does did have has had can could will would shall should may might
i me my we us our you your he him his she her it its they them their
this that these those here there what which who whom whose when where why how
so then next later else more still also too just very much really well now back again
not no yes yeah yep nope ok okay oh um uh huh hmm wait
go went say said tell told think thought know knew mean meant remember happen happened
""".split())


def tokenize(text, *, stopwords_enabled=False):
    import jieba
    jieba.setLogLevel(60)
    stopwords = CHINESE_STOPWORDS if stopwords_enabled else ()
    return [
        p for raw in jieba.lcut(text or '')
        if (p := raw.strip().lower()) and WORD.search(p) and p not in stopwords
    ]

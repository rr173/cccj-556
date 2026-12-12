# -*- coding: utf-8 -*-
"""可重开的 AAF 审片工作区。

针对本地 AAF 中指定合成的一条声音轨：原 AAF 为第 0 版保持原样；
编辑员可替换区间 / 插入 / 删除，每次确认产生递增修订号；审片员凭
修订号或审片单圈段登记文字意见，意见按内容跟随到当前稿；管理员可
归并历史；所有确认的操作经崩溃重开后保留。
"""

from .errors import (CommentError, EditError, RevisionError, ReviewSpaceError,
                     SheetError, SquashError, WorkspaceError)
from .model import (SAMPLE_RATE, CommentView, Filler, SheetView, SourceRef,
                    SourceSpan, TrackSegment)
from .workspace import ReviewWorkspace

__version__ = '1.0'

__all__ = [
    'ReviewWorkspace',
    'Filler', 'SourceRef', 'TrackSegment', 'SourceSpan', 'CommentView',
    'SheetView', 'SAMPLE_RATE',
    'ReviewSpaceError', 'WorkspaceError', 'EditError', 'RevisionError',
    'CommentError', 'SheetError', 'SquashError',
]

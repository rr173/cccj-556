# -*- coding: utf-8 -*-
"""审片工作区的异常类型。"""


class ReviewSpaceError(Exception):
    """工作区所有异常的基类。"""


class WorkspaceError(ReviewSpaceError):
    """工作区目录或 AAF 不符合要求。"""


class EditError(ReviewSpaceError):
    """编辑越界或源录音参数非法；轨道保持原样。"""


class RevisionError(ReviewSpaceError):
    """修订号不存在或已被归并，不能直接查阅。"""


class CommentError(ReviewSpaceError):
    """意见登记的区间非法。"""


class SheetError(ReviewSpaceError):
    """审片单不存在、已归还或操作非法。"""


class SquashError(ReviewSpaceError):
    """归并参数非法。"""

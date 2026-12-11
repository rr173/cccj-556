"""
Selective OP-Atom MXF linking.

Unlike :meth:`aaf2.content.ContentStorage.link_external_mxf`, which links
every package in an MXF file and can only be given a file path, the entry
point in this module links an explicitly selected set of packages chosen by
MobID.

MXF files with damaged header metadata are handled record by record: packages
that are independently complete are still linked, while every rejected
package gets an explicit result carrying the reason and the byte offset of
the offending record.
"""
from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

import os

from . import open as aaf_open
from .mxf import MXFFile


class LinkReport(object):
    """
    Result of a selective MXF link operation.

    Attributes:
        mxf_path:     path of the source MXF file
        requested:    requested MobID objects, in request order
        success:      MobIDs that were linked
        failed:       :class:`aaf2.exceptions.MXFLinkError` per rejected
                      request, in request order
        results:      MobID -> None on success, MXFLinkError on failure
        linked:       AAF mob objects created by the operation
    """

    def __init__(self, mxf_path, report):
        self.mxf_path = mxf_path
        self.requested = report['requested']
        self.success = report['success']
        self.failed = report['failed']
        self.results = report['results']
        self.linked = report['linked']

    @property
    def all_failed(self):
        return bool(self.requested) and not self.success

    def as_dict(self):
        return {
            'mxf_path': self.mxf_path,
            'requested': [str(m) for m in self.requested],
            'success': [str(m) for m in self.success],
            'failed': [e.as_dict() for e in self.failed],
            'results': {
                str(mob_id): (None if error is None else error.as_dict())
                for mob_id, error in self.results.items()
            },
            'linked': [str(mob.mob_id) for mob in self.linked],
        }

    def __repr__(self):
        return ("LinkReport(mxf_path=%r, success=%d, failed=%d)"
                % (self.mxf_path, len(self.success), len(self.failed)))


def link_mxf_packages(mxf_path, mob_ids, aaf_path):
    """
    Link selected packages from an OP-Atom MXF file into a new AAF file.

    Arguments:
        mxf_path:  path to a local OP-Atom MXF file. The file is opened
                   read only and never modified.
        mob_ids:   iterable of MobIDs (MobID objects or URN/hex strings)
                   identifying the material packages to link.
        aaf_path:  path of the AAF file to create. Must not already exist.

    Returns a :class:`LinkReport`. When every request fails no AAF file is
    created. When at least one package links, the AAF contains only the
    successful packages and their source package dependencies, with shared
    source packages appearing once and no media bytes copied.
    """
    if not mob_ids:
        raise ValueError("mob_ids must contain at least one MobID")

    if os.path.exists(aaf_path):
        raise IOError("AAF target already exists: %s" % aaf_path)

    mxf_file = MXFFile(mxf_path)

    # validate everything before creating any output file so that an all
    # failed request leaves no target behind
    report, closures, selected = mxf_file.plan_linking(mob_ids)

    if not any(result is None for result in report['results'].values()):
        return LinkReport(mxf_path, report)

    parent = os.path.dirname(os.path.abspath(aaf_path))
    if parent and not os.path.isdir(parent):
        raise IOError("target directory does not exist: %s" % parent)

    with aaf_open(aaf_path, 'w') as aaf:
        completed = mxf_file.link_packages(aaf, mob_ids)

    return LinkReport(mxf_path, completed)

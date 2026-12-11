from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

class AAFError(Exception):
    pass

class AAFAttachError(AAFError):
    pass

class AAFPropertyError(AAFError):
    pass

class CompoundFileBinaryError(AAFError):
    pass

class MXFLinkError(AAFError):
    """
    Raised/returned when linking one or more packages from an MXF file fails.

    Attributes:
        reason:     machine readable reason code, see ``reason``
        message:    human readable description
        mob_id:     the requested :class:`aaf2.mobid.MobID`, if known
        offset:     byte offset in the MXF file where the problem starts,
                    ``None`` when no file offset can be associated
        end_offset: byte offset directly after the offending record/field,
                    ``None`` when unknown
    """

    # reason codes
    NOT_OPATOM = "not_opatom"
    PACKAGE_NOT_FOUND = "package_not_found"
    DUPLICATE_PACKAGE = "duplicate_package_definition"
    MISSING_REFERENCE = "missing_reference"
    MISSING_FIELD = "missing_required_field"
    CORRUPT_RECORD = "corrupt_record"
    TRUNCATED_HEADER = "truncated_header"
    UNSUPPORTED_DESCRIPTOR = "unsupported_descriptor"
    UNSUPPORTED_COMPONENT = "unsupported_component"
    LINK_FAILED = "link_failed"

    def __init__(self, reason, message=None, mob_id=None, offset=None,
                 end_offset=None):
        self.reason = reason
        self.message = message or reason
        self.mob_id = mob_id
        self.offset = offset
        self.end_offset = end_offset
        super(MXFLinkError, self).__init__(self.message)

    def as_dict(self):
        return {
            'reason': self.reason,
            'message': self.message,
            'mob_id': str(self.mob_id) if self.mob_id is not None else None,
            'offset': self.offset,
            'end_offset': self.end_offset,
        }

    def __repr__(self):
        return "MXFLinkError(%r, mob_id=%s, offset=%s)" % (
            self.reason, self.mob_id, self.offset)

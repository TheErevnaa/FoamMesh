#!/usr/bin/env python
# -*- coding: utf-8 -*-

from typing import Optional

from foammesh.support.validation import validateFloat

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QLineEdit

from widgets.typed_number import NumberEdit


class FloatEdit(NumberEdit):
    def validate(self, name: str, low: Optional[float] = None,
                 high: Optional[float] = None, lowInclusive=True, highInclusive=True):
        return validateFloat(self.text(), name, low, high, lowInclusive, highInclusive)


class IdentifierEdit(QLineEdit):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setValidator(QRegularExpressionValidator(QRegularExpression(r'^[A-Za-z][A-Za-z0-9_.]*'), self))


class MonitorNameEdit(QLineEdit):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setValidator(QRegularExpressionValidator(QRegularExpression(r'^[A-Za-z_][A-Za-z0-9_.-]*'), self))


class IntEdit(NumberEdit):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, whole=True, **kwargs)

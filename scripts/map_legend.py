#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared constants for map export figures."""

# The three figures every map export produces, in processing order. Shared so
# the exporter and doctor read one list instead of importing across concerns.
FIGURES = ('plan', 'control', 'current')

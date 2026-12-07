"""Drivers that ship with labmux.

A driver puts one kind of instrument behind the standard interface.  The ones
in this package were written from manuals, protocol specifications and vendor
source code, and tested against emulators of the instruments' protocols: none
of them has been run against its instrument by its author, and each says so
(``maturity = Maturity.EXPERIMENTAL``).  Treat them as a head start, run
``labmux check --driver <name> --connect`` with the instrument attached, and
report what happened.

Nothing is imported here: drivers are looked up by name through
:mod:`labmux.registry` and loaded on first use, so the optional dependencies
of one driver are never needed by a lab that does not use it.
"""

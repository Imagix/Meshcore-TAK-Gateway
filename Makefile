PACKAGE := $(shell dpkg-parsechangelog -SSource)

.PHONY: package clean

package:
	dpkg-buildpackage -us -uc -b

clean:
	debian/rules clean
	rm -f ../$(PACKAGE)_*.buildinfo ../$(PACKAGE)_*.changes

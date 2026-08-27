clean:
	rm *.csv

install:
	pip install -r .\requirements.txt

test:
	python -m pytest

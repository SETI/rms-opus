# Contributing to rms-opus

Thank you for your interest in contributing to rms-opus! This document provides guidelines and instructions for contributing to the project.

## Code of Conduct

We expect all contributors to follow our Code of Conduct, which ensures a welcoming and inclusive environment for everyone.
See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Getting Started

1. Fork the repository on GitHub
2. Clone your fork locally:

   ```bash
   git clone https://github.com/your-username/rms-opus.git
   cd rms-opus
   ```

3. Create a virtual environment and install the package with dev dependencies. The
   `dev` extra brings both database drivers, through the `mysql` and `postgresql`
   extras, and the MySQL one, `mysqlclient`, is compiled during the install, so the
   MySQL client development headers come first (on Debian or Ubuntu,
   `sudo apt-get install pkg-config default-libmysqlclient-dev build-essential`):

   ```bash
   python -m venv --upgrade-deps venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   pip install -e ".[dev]"
   ```

## Development Workflow

1. Create a new branch for your feature or bugfix:

   ```bash
   git checkout -b feature/your-feature-name
   # or
   git checkout -b bugfix/issue-number
   ```

2. Make your changes, following our coding standards
3. Write or update tests as necessary
4. Run the tests and lint to ensure they pass:

   ```bash
   scripts/run-all-checks.sh
   ```

5. Commit your changes with a descriptive message:

   ```bash
   git commit -m "Add feature: description of your changes"
   ```

6. Push your branch to your fork:

   ```bash
   git push origin feature/your-feature-name
   ```

7. Open a Pull Request on GitHub

## Coding Standards

We follow these standards for all code contributions:

* **Python Style**: Follow PEP 8
* **Type Hints**: Use type hints for all function parameters and return values
* **Docstrings**: Document all classes and methods with docstrings following the Google style
* **Testing**: Include unit tests for new functionality
* **Compatibility**: Ensure compatibility with Python 3.12+

Example of a well-formatted function:

```python
def calculate_offset(image: NDArrayFloatType, model: NDArrayFloatType) -> tuple[float, float]:
    """Calculate the offset between an image and a model.

    Parameters:
        image: The observed image as a NumPy array
        model: The theoretical model as a NumPy array

    Returns:
        A tuple containing the (u, v) offset in pixels
    """
    # Implementation here
    return u_offset, v_offset
```

## Pull Request Process

1. Ensure all tests pass
2. Update documentation if necessary
3. Make sure your code is properly formatted and passes both ruff and mypy
4. Request a review from a maintainer
5. Address any feedback from reviewers

The maintainers will merge your PR once it meets all requirements.

## Testing

We use pytest for testing. To run the tests:

```bash
OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest
```

`OPUS_CONFIG` names the OPUS configuration file, and OPUS has no default location
for one; `tests/fixtures/opus_ci.toml` is the checked-in dummy configuration the CI
jobs use, and `scripts/run-all-checks.sh` sets it for you.

A bare `pytest` runs the holdings-free suite in `tests/` and nothing else. Two other
suites are asked for by name: `import_tests/` runs the import pipeline end to end
against a checked-in fixture of real, subsetted PDS metadata, needing a MySQL or
PostgreSQL server but no holdings, and `integration_tests/` needs a database a real
import has populated and, for some of them, the holdings behind it. The developer
guide's **Testing** chapter covers all three -- what each needs, how to run it, and how
to populate the database the integration suites want.

For more verbose output:

```bash
OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest -v
```

To run a specific test file:

```bash
OPUS_CONFIG=tests/fixtures/opus_ci.toml pytest tests/opus_support/test_units.py
```

## Documentation

We use Sphinx for documentation. To build the docs:

```bash
cd docs
make html
```

The generated documentation will be in `docs/_build/html`.

When adding new features, please update the relevant documentation:

* Update docstrings for new functions and classes
* Add examples if appropriate
* Update the user guide or developer guide if necessary

## Reporting Issues

If you find a bug or have a suggestion for improvement:

1. Check if the issue already exists in the GitHub issue tracker
2. If not, create a new issue with:
   * A clear, descriptive title
   * A detailed description of the issue
   * Steps to reproduce (for bugs)
   * Your environment information (Python version, OS, etc.)
   * Any relevant logs or screenshots

Thank you for contributing to rms-opus!

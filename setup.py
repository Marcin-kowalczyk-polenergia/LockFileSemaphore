from setuptools import setup, find_packages

setup(
    name="LockFileSemaphore",
    version="3.1.3",
    author="Marcin Kowalczyk",
    license="MIT",
    project_urls={
        "Source": "https://github.com/Marcin-kowalczyk-polenergia/LockFileSemaphore",
        "Issues": "https://github.com/Marcin-kowalczyk-polenergia/LockFileSemaphore/issues",
        "Changelog": "https://github.com/Marcin-kowalczyk-polenergia/LockFileSemaphore/blob/main/CHANGELOG.md",
    },
    description="Robust file-based semaphore with stale lock recovery and context manager support.",
    long_description=open("README.md", encoding="utf-8").read(),
    long_description_content_type="text/markdown",
    packages=find_packages(exclude=("tests", "tests.*")),
    python_requires=">=3.11",
    classifiers=[
        "Programming Language :: Python :: 3",
        "Operating System :: OS Independent",
    ],
)

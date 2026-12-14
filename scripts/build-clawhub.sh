#!/bin/sh
# Stage the ClawHub skill folder: SKILL.md + the script + the example config.
# Publish with: clawhub skill publish dist/chompass-meal --slug chompass-meal --name "Chompass Meal Logger" ...
set -eu
cd "$(dirname "$0")/.."
rm -rf dist/chompass-meal
mkdir -p dist/chompass-meal
cp skill/SKILL.md chompass_meal.py examples/chompass-meal.env.example LICENSE dist/chompass-meal/
echo dist/chompass-meal

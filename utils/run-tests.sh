#!/bin/bash

pushd tests
    rspec test_parseconfig.rb test_editor_session.rb
popd

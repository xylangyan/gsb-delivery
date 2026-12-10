#!/bin/bash

pushd tests
    rspec test_parseconfig.rb test_parseconfig_release.rb
popd

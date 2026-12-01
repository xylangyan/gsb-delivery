# Getting Started

This guide explains how to use this gem and provides a brief overview of the features.

## Installation

Add the gem to your project:

~~~bash
$ bundle add fiber-storage
~~~

## Usage

Fiber storage is similar to thread local storage and fiber local storage. It is a hash-like object that is associated with a fiber. It is used to store per-fiber state. However, unlike thread and fiber local storage, fiber storage is inherited across fibers, including across threads which have a main fiber.

Fiber storage is useful for storing per-request or per-operation state. For example, you might store the current user or the current operation. This allows you to access this state from anywhere in the call stack, including nested fibers and threads.

```ruby
require 'fiber/storage'

Fiber[:x] = 10

Fiber.new do
	Fiber[:x] # => 10
end.resume

Thread.new do
	Fiber[:x] # => 10
end.join
```

## Scoped Storage

Plain fiber storage is a hash shared (by shallow copy) with child fibers. If several operations run interleaved in the same process — for example, one worker cleaning records for multiple entry points — you may want stronger isolation: each operation should keep the options it started with, even if the surrounding storage is replaced while the operation is suspended.

`Fiber::Storage.scoped` installs a versioned snapshot of the current storage for the duration of a block, and restores the previous storage afterwards. It works on any fiber, including a reused `Fiber.current`:

```ruby
Fiber[:permissions] = {read: units, audit: units}

Fiber::Storage.scoped do
	# A deep copy of the storage: nested hashes and arrays are private to
	# this operation, but references that were shared in the source (e.g.
	# the same units table used by both :read and :audit) remain shared
	# within the snapshot.
	Fiber[:permissions][:read][:length] = "cm"
	Fiber[:permissions][:audit] # => sees the same modification.

	Fiber::Storage.version # => 1 (for example)
end

# The previous storage is restored, so the temporary snapshot cannot
# pollute later operations.
```

Child fibers created inside the block inherit the snapshot as usual, so asynchronous sub-tasks see the same options.

Within an operation, `Fiber::Storage.with` applies explicit temporary overrides which are rolled back when the block exits — including when it is cancelled by an exception — without touching anything else:

```ruby
Fiber::Storage.scoped do
	Fiber::Storage.with(units: {length: "yd"}) do
		Fiber::Storage.version # => a new, temporary version
	end

	Fiber[:units] # => unchanged
end
```

Every snapshot has a distinct `Fiber::Storage.version`, so committed results can record which version of the options was actually in effect — the original version captured when the operation started, or a temporary version from `Fiber::Storage.with`.

#ifndef SQLITE3_AGGREGATOR_RUBY
#define SQLITE3_AGGREGATOR_RUBY

#include <sqlite3_ruby.h>

VALUE rb_sqlite3_define_aggregator2(VALUE self, VALUE aggregator, VALUE ruby_name);

VALUE rb_sqlite3_define_window_aggregator2(VALUE self, VALUE aggregator, VALUE ruby_name);

void rb_sqlite3_aggregator_init(void);

/* Pins every aggregator wrapper and its live instances. sqlite holds raw
 * pointers to the wrappers, and stores each instance's VALUE in its aggregate
 * context. */
void rb_sqlite3_aggregator_pin(VALUE aggregators);

/* Returns Qtrue when the linked sqlite exposes sqlite3_create_window_function,
 * so a Ruby handler's inverse/value callbacks can actually be driven by OVER. */
VALUE rb_sqlite3_supports_window_functions(VALUE self);

#endif

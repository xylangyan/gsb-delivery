enum Priority {
    STANDARD = 0,
    EXPRESS = 11,
    PRIORITY = 2,
}

struct Detail {
    1: optional Priority level = Priority.EXPRESS,
    2: optional i32 code = 7,
}

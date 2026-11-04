"""Identify PAD placeholders, including course-specific exercise descendants."""


def is_pad_group_name(short_name):
    return (short_name == "VSI_PADALCI" or short_name.endswith("_PAD")
            or "_PAD_" in short_name)

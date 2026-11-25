"""Choose a neighbor after the format-specific editor verifies its geometry."""


def choose_input_cell(right, below, direction, *, below_blank, column_headers):
    if direction == "below":
        return below
    if direction is None and below_blank and (right is None or column_headers):
        return below
    return right

from dataclasses import dataclass, field


def ratio(a: int, b: int) -> float | None:
    return a / b if b else None


@dataclass
class Scores:
    maximum: int
    labelled: int = 0
    matrix: list[list[int]] = field(init=False)

    def __post_init__(self):
        self.matrix = [[0] * (self.maximum + 1) for _ in range(self.maximum + 1)]

    def add(self, label: int | None, prediction: int | None) -> None:
        if label is not None:
            self.labelled += 1
            if prediction is not None:
                self.matrix[label][prediction] += 1

    def report(self) -> dict:
        # Row = human level, column = predicted level. Presence means any score above zero.
        n = sum(map(sum, self.matrix))
        tn = self.matrix[0][0]
        fp = sum(self.matrix[0]) - tn
        fn = sum(row[0] for row in self.matrix) - tn
        tp = n - tn - fp - fn
        levels = range(self.maximum + 1)
        actual = list(map(sum, self.matrix))
        predicted = list(map(sum, zip(*self.matrix)))
        error = sum(abs(i - j) * self.matrix[i][j] for i in levels for j in levels)
        observed = sum((i - j)**2 * self.matrix[i][j] for i in levels for j in levels)
        expected = sum((i - j)**2 * actual[i] * predicted[j] for i in levels for j in levels)
        return {
            "labelled": self.labelled, "scored": n, "coverage": ratio(n, self.labelled),
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
            "f1": ratio(2 * tp, 2 * tp + fp + fn),
            "exact_accuracy": ratio(sum(self.matrix[i][i] for i in levels), n),
            "mae": ratio(error, n), "quadratic_kappa": 1 - n * observed / expected if expected else None,
            "matrix": self.matrix,
        }

import random

SUITS = ("pin", "sou", "man")
SUIT_LABELS = {
    "pin": "筒子（ピンズ）",
    "sou": "索子（ソウズ）",
    "man": "萬子（マンズ）",
}
SUIT_SUFFIX = {
    "pin": "p",
    "sou": "s",
    "man": "m",
}
SUIT_FILE_PREFIX = {
    "pin": "circle",
    "sou": "bamboo",
    "man": "character",
}

DECK = [i for i in range(1, 10) for _ in range(4)]


def check_meld(temp: list[int]) -> bool:
    if not temp:
        return True
    first = temp[0]
    if temp.count(first) >= 3:
        t2 = temp.copy()
        for _ in range(3):
            t2.remove(first)
        if check_meld(t2):
            return True
    if (first + 1) in temp and (first + 2) in temp:
        t3 = temp.copy()
        t3.remove(first)
        t3.remove(first + 1)
        t3.remove(first + 2)
        if check_meld(t3):
            return True
    return False


def check_agari(hand: list[int]) -> bool:
    if len(hand) != 14:
        return False
    for i in range(1, 10):
        if hand.count(i) >= 2:
            temp = hand.copy()
            temp.remove(i)
            temp.remove(i)
            if check_meld(temp):
                return True
    return False


def generate_question(suit: str | None = None) -> tuple[str, list[int], list[int]]:
    if suit not in SUITS:
        suit = random.choice(SUITS)
    while True:
        hand = sorted(random.sample(DECK, 13))
        waits = []
        for i in range(1, 10):
            temp = sorted(hand + [i])
            if check_agari(temp):
                waits.append(i)
        if len(waits) >= 4:
            return suit, hand, waits
"""웹 화면과 이메일이 함께 쓰는 표시 형식."""


def euro(value):
    if value is None:
        return "–"
    return f"{value:,.0f} €".replace(",", ".")


def decimal(value):
    if value is None:
        return "–"
    return f"{value:g}".replace(".", ",")

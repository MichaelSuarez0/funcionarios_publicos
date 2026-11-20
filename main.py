from datetime import datetime
from pathlib import Path

from funcionarios_publicos import main_scrapy


def main():
    date = datetime.now()
    date_formatted = date.strftime("%Y%m%d")
    year = date.year
    output_name = f"funcionarios_publicos_{date_formatted}.csv"
    output_folder = Path(__file__).parent / "data" / str(year)
    output_folder.mkdir(exist_ok=True)
    output_path = output_folder / output_name

    main_scrapy(output_path)


if __name__ == "__main__":
    main()

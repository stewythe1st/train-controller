FROM arm64v8/python:3.11.14-bookworm
WORKDIR /usr/src/app
RUN wget  https://deb.libre.computer/repo/pool/main/libr/libretech-keyring/libretech-keyring_2024.05.19_all.deb && dpkg -i *.deb && rm *.deb
RUN apt update && apt install -y gpiod python3-libgpiod
ENV PYTHONPATH="/usr/lib/python3/dist-packages/"
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY main.py ./
COPY html/ ./html/
EXPOSE 1883 4567
CMD [ "python", "-u", "./main.py" ]

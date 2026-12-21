ARG BUILD_FROM
FROM $BUILD_FROM

# Home Assistant builds an add-on with only its own folder as the context, so
# this fetches the develop branch instead of copying from the repo. ADD
# re-downloads it on every build, so Rebuild picks up the latest develop.
ARG SOURCE_URL=https://github.com/joeShuff/printer-queue/archive/refs/heads/develop.tar.gz

RUN apk add --no-cache gcc musl-dev libffi-dev

WORKDIR /app

ADD ${SOURCE_URL} /tmp/source.tar.gz
RUN mkdir /tmp/source \
 && tar -xzf /tmp/source.tar.gz -C /tmp/source --strip-components=1 \
 && pip3 install --no-cache-dir --break-system-packages -r /tmp/source/requirements.txt \
 && cp -r /tmp/source/app ./app \
 && cp /tmp/source/addon/run.sh /run.sh \
 && chmod a+x /run.sh \
 && rm -rf /tmp/source /tmp/source.tar.gz

CMD ["/run.sh"]

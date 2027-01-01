# The work machine of a skill eval. No network at run time, no secrets, nothing mounted.
# GNU tools: busybox sed and grep behave differently from the ones on a node.
FROM alpine:3.22
RUN apk add --no-cache bash coreutils findutils gawk git grep jq procps python3 sed tzdata

# Learning note: load generator (#16)

## The concept

The concept mainly involved generating test cases. The generator produces simulated data so that future issues, once they are solved, can be tested without using the actual sensor. Based on the simulated data, we can extrapolate performance and other behaviour. The main goal of the generator was to produce test cases and real-life scenarios, so that we can test the important scenarios and identify edge cases, some of which were identified.

One of the learnings was edge-case identification, and the edge case identified was duplicates. That led to MQTT quality of service: whether it should be 0, 1 or 2, and the benefits and drawbacks of each. If I were to implement one of them, I would need extra information to tell readings apart, such as a node ID, boot ID and sample ID.

## One gotcha

The seed and RNG generation. I couldn't do traditional random generation, because the sensors have certain tolerance values and the simulated data should ideally fall between them. A few abnormal values could be included, but ideally the data stays within those ranges.

## Link

- Issue #16: https://github.com/Adyanth-212/EchoTwin/issues/16
